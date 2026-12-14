# SPDX-FileCopyrightText: 2025 András Vukics
# SPDX-License-Identifier: GPL-3.0-or-later

"""
The manual console: direct access to the apparatus's channels from a notebook, for alignment
and debugging, through `resources/ADwin/WignerTimeConsole.bas` loaded as process 10.

It works from the tables the timelines use. `panel` joins `connections` to `devices`, so a
channel is named, converted and bounded in one place only (D22). An analogue value goes
through its device's `to_V`, a function where it is one, and then through
`conversion.to_digits` with its module's range, width and gain from the machine
specifications, the conversion the sequencer's arrays are made with (D11). The console
has no notion of a timeline beyond the one it takes its starting values from.

**Shadow state, not a mailbox.** `configure` writes the panel into the program as a list of
entries, one per variable. `set_value` writes one word, the digits wanted for one entry, and
returns without waiting. The program's sweep writes to the hardware wherever the wanted digits
differ from the ones last written, so repeated values coalesce and nothing on either side waits
on the other. The mailbox this replaced made Python poll `Par_73` until the program had served
the previous request, and both explanations kept for the fault in which the processor saturated
for seconds at a time involved that loop (D22).

The contract with the program, whose `#define`s must agree with the numbers below:

- `data_51[i]` / `data_52[i]`: the digits wanted for entry `i`, written here, and the digits
  last written to the hardware, written by the program. -1 in `data_52` means write again; -2 in
  either means unknown.
- `data_53[i]` / `data_54[i]`: the module and channel of entry `i`, in the panel's row order.
- `data_56[i]`: 1 where entry `i` is a digital line, which takes 0 or 1, and 0 where it is
  analogue. The program programs the module of every digital entry as outputs (D18).
- `data_55[i]`: 1 where the program has written entry `i` since it started, which is what makes
  its value one set on the console rather than one a run left there. `jumps` reads it.
- `Par_75`: the number of entries. `configure` sets it to 0 while it rewrites them.
- `Par_78`: a token `configure` draws, so that a panel configured again elsewhere makes the old
  one refuse, rather than write its values into another panel's entries.
- `Par_74`, `Par_77`: hardware writes and sweeps since the program started, for `health`.
- `Par_76`: the value of `adwin.PAR__SEQUENCES__FINISHED` the program last saw.

**After a run.** A sequence stops the console for its run, and starts it again afterwards if it
was running. The program then adopts the run's final state (maintainer's policy, 2026-09-27):
an entry the final state names takes its digits. One it does not name keeps what the console
last wrote, since the final state must name every channel the run touches (A26), so the run
left that channel alone (#206). Nothing is written to either, and anything wanted before or
during the run is discarded. An entry the console had not yet written is unknown. `set_value` refuses while a sequence owns the outputs. A
start by hand, with no run since, writes every entry again from what was wanted.

The widgets of `create_UI` show the adopted state at the next move, with their `Refresh`
button, or by themselves while `Automatic refresh` is on, which shows a value set by name
too. The automatic one looks at the machine every `REFRESH__PERIOD`, during a run too, and
only reads.

**Before a run.** `adwin.core.upload` warns about each analogue channel set on the console that
the run will jump from its value, whether in the initial state or at the first row that commands
it (`jumps`). The MOT coils are the case in point: the lab adjusts them by hand between runs,
and without the warning the run would move them from that value without comment.
"""

import asyncio
import importlib.util
import random
import traceback
from typing import NamedTuple

import numpy as np

import wignertime.adwin as wt_adwin
from wignertime import conversion, device
from wignertime import variable as wt_variable
from wignertime.adwin import internal as wt_internal
from wignertime.internal import dataframe as wt_frame

PROCESS = 10
"""The process number in the header of `WignerTimeConsole.bas`."""

ENTRIES__MAX = 512
"""`consoleMaxEntries` in the program: 16 modules of 32 channels."""

DATA__WANTED = 51
DATA__WRITTEN = 52
DATA__MODULE = 53
DATA__CHANNEL = 54
DATA__TOUCHED = 55
DATA__DIGITAL = 56

PAR__WRITES = 74
PAR__ENTRIES = 75
PAR__SEQUENCES__SEEN = 76
PAR__SWEEPS = 77
PAR__TOKEN = 78

DIGITS__REASSERT = -1
DIGITS__UNKNOWN = -2

REFRESH__PERIOD = 1.0
"""
Seconds between two looks at the machine while the widgets' automatic refresh is on. A look
reads two parameters and the digits wanted for the panel's entries. During a run,
`adwin.core.wait` asks for the process's status every `adwin.core.POLL__PERIOD`.
"""


class OutputsOwned(RuntimeError):
    """
    A sequence owns the outputs, so a value is refused: after the run the apparatus holds the
    run's final state, and the console adopts it.
    """

    def __init__(self, owner):
        self.owner = owner
        super().__init__(
            "A sequence, process {}, owns the outputs, so the value is refused. After the run"
            " the apparatus holds its final state, which the console adopts.".format(
                owner
            )
        )


class Console(NamedTuple):
    """
    A console configured with a panel: the machine, the panel `table` whose rows are its
    entries, and the `token` that `configure` drew for it.
    """

    machine: object
    table: wt_frame.CLASS
    token: int


def panel(connections, devices, timeline__defaults, machine_specifications=None):
    """
    The table the console works from: `connections` joined to `devices`, with a
    `default_value` per variable, the last value `timeline__defaults` gives it (normally the
    lab's `experiment.init()`), and what `_conversions` adds from `machine_specifications`
    (`adwin.internal.SPECIFICATIONS__DEFAULT` when not given), as the pipeline reads them.

    The two tables must describe the same apparatus (`device.check_correspondence`). Here
    that matters more than anywhere: a variable with no device is taken for a digital line,
    so an analogue channel whose device name was mistyped would be switched between digits
    0 and 1, that is, to -10 V. Every analogue variable needs finite bounds, which are its
    slider's range.

    A variable the defaults do not mention keeps NaN as its `default_value`, is reported, and is
    left as it is: `configure` writes nothing to it until it is set. A lab may leave a channel
    out of its initial state so that it keeps its value between runs, and building the console
    should not undo that.
    """
    device.check_correspondence(connections, devices)
    wt_internal.check_unique(connections, devices)
    table = _conversions(wt_frame.join(connections, devices), machine_specifications)

    analogue = table["to_V"].notna()
    unbounded = table.loc[
        analogue
        & ~(np.isfinite(table["value__min"]) & np.isfinite(table["value__max"])),
        "variable",
    ]
    if len(unbounded):
        raise ValueError(
            "The console bounds each analogue slider by its device's `value__min` and"
            " `value__max`, and these have none, or an infinite one: {}.".format(
                sorted(unbounded)
            )
        )

    defaults = (
        wt_frame.sort(timeline__defaults, "time")  # stably, so the last written wins
        .groupby("variable")["value"]
        .last()
        .rename("default_value")
        .reset_index()
    )
    table = wt_frame.join(table, defaults)

    missing = sorted(table.loc[table["default_value"].isna(), "variable"])
    if missing:
        print(
            "console: the defaults give no value for {}; the console leaves them as they are"
            " until they are set.".format(missing)
        )

    return table


def _conversions(table, machine_specifications=None):
    """
    `table`, connections joined to devices, with what the console needs from the machine
    specifications: `digital`, true for a variable on a digital module, and for each analogue
    variable its module's conversion to digits, as `voltage__min`, `voltage__max` (the
    module's range over its gain) and `bits`.

    A variable of the wrong kind for its module would be written as that kind: a digital line
    on an analogue module goes to its DAC as the digits 0 or 1, that is, to the bottom of its
    range (A16). So the kinds are checked here, as the pipeline checks them.
    """
    specifications = wt_internal.specifications(machine_specifications)
    wt_internal.check_modules_described(table, specifications)
    digital = wt_internal.modules__digital(specifications)
    wt_internal.check_module_kinds(table, digital)

    table = table.copy()
    table["digital"] = table["module"].isin(digital)
    table["voltage__min"] = np.nan
    table["voltage__max"] = np.nan
    table["bits"] = np.nan
    for module in sorted(set(table.loc[~table["digital"], "module"])):
        spec = wt_internal.conversion__module(specifications, int(module))
        mask = table["module"] == module
        v_min, v_max = np.asarray(spec["voltage_range"], dtype=float) / spec["gain"]
        table.loc[mask, "voltage__min"] = v_min
        table.loc[mask, "voltage__max"] = v_max
        table.loc[mask, "bits"] = spec["num_bits"]
    return table


def to_digits(row, value):
    """The digits for `value` of the panel's analogue `row`, as the sequencer gets them."""
    voltage = row.to_V(value) if callable(row.to_V) else value * row.to_V
    return int(
        conversion.to_digits(
            voltage,
            voltage_range=[row.voltage__min, row.voltage__max],
            num_bits=int(row.bits),
        )
    )


def from_digits(row, digits):
    """
    The value of the panel's `row` whose digits are `digits`. The digits give the voltage
    exactly, as `conversion.to_digits` is linear. A linear `to_V` then gives the value; a
    calibration function, which cannot in general be inverted, is inverted by interpolation
    over the row's range, which assumes that it is monotonic there.
    """
    v_min, v_max = row.voltage__min, row.voltage__max
    step = (v_max - v_min) / (2 ** int(row.bits) - 1)
    voltage = v_min + digits * step
    # 0 V falls on the boundary between two codes, and is read back as 0 rather than as the
    # middle of the code it was rounded to, half a step away.
    if abs(voltage) <= step / 2:
        voltage = 0.0
    if not callable(row.to_V):
        return float(voltage / row.to_V)

    grid = np.linspace(row.value__min, row.value__max, 4097)
    voltages = np.vectorize(row.to_V)(grid)
    order = np.argsort(voltages)
    return float(np.interp(voltage, voltages[order], grid[order]))


def _index(table, name):
    positions = np.flatnonzero(table["variable"].to_numpy() == name)
    if not len(positions):
        raise ValueError(
            "The panel has no variable {!r}. It has: {}.".format(
                name, sorted(table["variable"])
            )
        )
    return int(positions[0])


def _digits(table, name, value):
    """
    The entry index and digits for setting `name` to `value`: 0 or 1 for a digital line, and
    for an analogue one a value inside its device's range, checked by
    `device.check_within_range` as a timeline's values are.
    """
    index = _index(table, name)
    row = table.iloc[index]
    if wt_frame.isnull(row["to_V"]):
        if value not in (0, 1):
            raise ValueError(
                "{} is a digital line, so it takes 0 or 1, not {!r}.".format(
                    name, value
                )
            )
        return index, int(value)

    device.check_within_range(
        wt_frame.new(
            {
                "variable": [name],
                "value": [float(value)],
                "value__min": [row["value__min"]],
                "value__max": [row["value__max"]],
            }
        )
    )
    # The module's own range, as the pipeline checks it (A22): device limits may be absent
    # or wider, and digits outside the DAC's width would be written as they stand.
    digits = to_digits(row, value)
    if not 0 <= digits <= 2 ** int(row["bits"]) - 1:
        raise ValueError(
            "{} = {!r} is outside the range of its module, {:g} to {:g} V.".format(
                name, value, row["voltage__min"], row["voltage__max"]
            )
        )
    return index, digits


def configure(machine, table):
    """
    Writes the panel into the console program as its entries, each wanting its
    `default_value`, and returns the `Console`. The program writes them to the hardware, except
    the variables without a default, which are unknown until they are set.

    The entries are rewritten with their count at 0, so that the program never sweeps a
    half-written list, and a fresh token is drawn. A run finished before this does not count
    as one the program has yet to adopt, since these values are newer.
    """
    owner = machine.Get_Par(wt_adwin.PAR__SEQUENCE__OWNER)
    if owner:
        raise OutputsOwned(owner)
    if len(table) > ENTRIES__MAX:
        raise ValueError(
            "The console holds at most {} entries, and this panel has {}.".format(
                ENTRIES__MAX, len(table)
            )
        )

    wanted = [
        DIGITS__UNKNOWN if wt_frame.isnull(value) else _digits(table, name, value)[1]
        for name, value in zip(table["variable"], table["default_value"])
    ]
    count = len(table)
    machine.Set_Par(PAR__ENTRIES, 0)
    for number, values in (
        (DATA__MODULE, [int(m) for m in table["module"]]),
        (DATA__CHANNEL, [int(c) for c in table["channel"]]),
        (DATA__WANTED, wanted),
        (DATA__WRITTEN, [DIGITS__REASSERT] * count),
        (DATA__TOUCHED, [0] * count),
        (DATA__DIGITAL, [int(d) for d in table["digital"]]),
    ):
        machine.SetData_Long(values, number, 1, count)
    machine.Set_Par(
        PAR__SEQUENCES__SEEN, machine.Get_Par(wt_adwin.PAR__SEQUENCES__FINISHED)
    )
    token = random.randrange(1, 2**31 - 1)
    machine.Set_Par(PAR__TOKEN, token)
    machine.Set_Par(PAR__ENTRIES, count)
    return Console(machine, table, token)


def set_value(console, name, value):
    """
    Sets the variable `name` to `value`, in its own unit, and returns without waiting: the
    program writes it to the hardware within a sweep or two.

    Refuses while a sequence owns the outputs (`OutputsOwned`), when the console process is
    not running, and when the console has been configured again since `console` was, from this
    notebook or another, since its entries are then another panel's.
    """
    machine = console.machine
    owner = machine.Get_Par(wt_adwin.PAR__SEQUENCE__OWNER)
    if owner:
        raise OutputsOwned(owner)
    if machine.Get_Par(PAR__TOKEN) != console.token:
        raise RuntimeError(
            "The console has been configured again since this panel was, so its entries are"
            " another panel's. Configure it again, or rebuild the widgets."
        )
    if machine.Process_Status(PROCESS) == 0:
        raise RuntimeError(
            "The console, process {}, is not running, so nothing would write the value. Load"
            " `WignerTimeConsole.bas` and start it.".format(PROCESS)
        )

    index, digits = _digits(console.table, name, value)
    machine.SetData_Long([digits], DATA__WANTED, index + 1, 1)


def readback(console):
    """
    What the console program holds for each variable of the panel: a frame of `variable`,
    `value` (NaN where unknown), and `pending`, true where the value wanted has not yet been
    written to the hardware. That should last a sweep or two at most.

    After a run, this is the final state the program adopted, and what the console last wrote
    for the variables the final state does not name, which the run left alone (#206).
    """
    machine, table = console.machine, console.table
    count = len(table)
    wanted = np.asarray(machine.GetData_Long(DATA__WANTED, 1, count))
    written = np.asarray(machine.GetData_Long(DATA__WRITTEN, 1, count))

    return wt_frame.new(
        {
            "variable": list(table["variable"]),
            "value": _values(table, wanted),
            "pending": list((wanted >= 0) & (wanted != written)),
        }
    )


def _values(table, wanted):
    """The value of each row of the panel `table` whose digits are `wanted`, NaN where unknown."""
    values = []
    for row, digits in zip(table.itertuples(), wanted):
        if digits == DIGITS__UNKNOWN:
            values.append(np.nan)
        elif wt_frame.isnull(row.to_V):
            values.append(float(digits))
        else:
            values.append(from_digits(row, digits))
    return values


def final_state(machine, table):
    """
    The final state of the last upload, as `{variable: value}` for the variables of the
    `panel` it sets, read from the arrays `upload` writes for the sequencer's `finish:`.
    """
    by_port = {(row.module, row.channel): row for row in table.itertuples()}
    state = {}

    count = machine.Get_Par(wt_adwin.PAR__FINISH__ANALOGUE)
    if count:
        first = wt_adwin.DATA__FINISH__ANALOGUE
        modules, channels, digits = (
            np.asarray(machine.GetData_Long(first + i, 1, count)) for i in range(3)
        )
        for module, channel, digit in zip(modules, channels, digits):
            row = by_port.get((int(module), int(channel)))
            if row is not None:
                state[row.variable] = from_digits(row, digit)

    count = machine.Get_Par(wt_adwin.PAR__FINISH__DIGITAL)
    if count:
        first = wt_adwin.DATA__FINISH__DIGITAL
        modules, channels, values = (
            np.asarray(machine.GetData_Long(first + i, 1, count)) for i in range(3)
        )
        for module, channel, value in zip(modules, channels, values):
            row = by_port.get((int(module), int(channel)))
            if row is not None:
                state[row.variable] = int(value)

    return state


class Jump(NamedTuple):
    """
    An analogue channel that a run will move, at once, from a value set on the console: the
    `variable`, the value it `held`, the value the run first `commanded`, both in its own unit,
    and the `cycle` at which the run does so, negative for the initial state.
    """

    variable: str
    held: float
    commanded: float
    cycle: int


def jumps(machine, analogue, connections, devices, machine_specifications=None):
    """
    The `Jump`s of a run whose analogue rows are `analogue`, as `adwin.core.convert` gives them:
    each analogue channel that holds a value written by the console since it last started, and
    whose first value in the run differs from it by more than one DAC step.

    Only values the console wrote count. After a run the console holds the run's final state,
    and a jump from that is part of the sequence, not a surprise. Nothing is reported when the
    console has not yet seen the last run that finished, because its record is then older than
    what the apparatus holds.
    """
    count = machine.Get_Par(PAR__ENTRIES)
    seen = machine.Get_Par(PAR__SEQUENCES__SEEN)
    if not count or seen != machine.Get_Par(wt_adwin.PAR__SEQUENCES__FINISHED):
        return []

    first = {}
    for cycle, module, channel, digits in analogue:
        if cycle != wt_adwin.CONTEXTS__SPECIAL["ADwin_Finish"]:
            first.setdefault((int(module), int(channel)), (int(cycle), int(digits)))

    table = _conversions(wt_frame.join(connections, devices), machine_specifications)
    by_port = {(int(r.module), int(r.channel)): r for r in table.itertuples()}
    modules, channels, written, touched = (
        np.asarray(machine.GetData_Long(number, 1, count))
        for number in (DATA__MODULE, DATA__CHANNEL, DATA__WRITTEN, DATA__TOUCHED)
    )

    found = []
    for module, channel, held, mark in zip(modules, channels, written, touched):
        port = (int(module), int(channel))
        if not mark or held < 0 or port not in first or port not in by_port:
            continue
        cycle, digits = first[port]
        if abs(digits - held) > 1:
            row = by_port[port]
            found.append(
                Jump(
                    row.variable,
                    from_digits(row, held),
                    from_digits(row, digits),
                    cycle,
                )
            )
    return found


class Health(NamedTuple):
    """
    A snapshot of the machine as the console sees it. `workload` is ADwin's processor workload
    in percent, `sweeps` the program's heartbeat and `writes` its hardware writes since it
    started. They are for the fault reported in the lab, the processor saturating for seconds
    at a time while the console is in use: sampled over a session, they date an episode, and
    show whether the console was writing while it lasted.
    """

    workload: int
    console: int
    owner: int
    entries: int
    sweeps: int
    writes: int


def health(machine):
    """The console's `Health` now."""
    return Health(
        workload=machine.Workload(),
        console=machine.Process_Status(PROCESS),
        owner=machine.Get_Par(wt_adwin.PAR__SEQUENCE__OWNER),
        entries=machine.Get_Par(PAR__ENTRIES),
        sweeps=machine.Get_Par(PAR__SWEEPS),
        writes=machine.Get_Par(PAR__WRITES),
    )


class UI(NamedTuple):
    """
    What `create_UI` returns: the `widget` that shows the panel, and the `Console` it writes
    through, for `set_value` and `readback` by name beside it (#201). It unpacks, as in
    `ui, c = create_UI(machine, table)`, and in a notebook it shows its widget.
    """

    widget: object
    console: Console

    def _ipython_display_(self):
        from IPython.display import display

        display(self.widget)


def create_UI(machine, table, continuous_update=True, automatic_refresh=False):
    """
    Configures the console with the `panel` and returns its `UI`: the widgets, and the
    `Console` they write through. The widgets are a vertical slider per analogue variable, a
    toggle per digital line, a button that shows what the program holds, a toggle that makes
    them follow it by themselves, and a line for messages. Configuring writes every default
    to the apparatus; a variable without one is marked as unknown and left as it is.

    A slider sends its value while it is dragged, since a write costs one driver call and
    repeated values coalesce in the program. `continuous_update=False` sends it on release.

    A value that is refused, because a sequence owns the outputs or the console is not
    running, puts the widget back and says why, so that the widgets show what was asked for.
    After a run the widgets are brought up to the adopted final state at the next move, or
    with the button. A variable the final state does not name keeps its value, since the run
    left it alone (#206). A variable whose value is unknown is marked until it is set.

    While `Automatic refresh` is on (#237), the widgets show what the program holds without
    being asked, within `REFRESH__PERIOD`: the state a run leaves, and a value set by name with
    `set_value`, from this notebook or from elsewhere. The button is then disabled, having
    nothing left to do. A look at the machine reads two parameters and the digits wanted, and
    writes nothing. It is made during a run too, as `adwin.core.wait` asks for the status. The
    marks show what is unknown: no message is written, since a scan would write one per shot.
    It is off at first, because it talks to the machine without being asked, unless
    `automatic_refresh=True` asks: the toggle is then switched on when the panel is first
    shown. It switches itself off, and says why, when the console has been configured again
    since, or when a look fails.

    The looks are a task of the event loop the toggle is switched in, where the widgets' own
    callbacks run, so they need a notebook. Where the notebook serves its widgets on a thread
    of their own, as JupyterLab does by default, the widgets follow a scan while its cell is
    still running, and the looks then come from that thread while the cell makes its own
    calls to the machine, as a slider's moves do. Elsewhere they catch up when the cell is
    done.

    `automatic_refresh=True` does not switch the toggle on in the cell that makes the panel,
    because the looks would then run where the cells do, beside the widgets' callbacks and
    not in turn with them. The notebook is asked to report that the toggle is shown, and the
    report, which arrives as a click does, switches it on. This uses ipywidgets' count of a
    widget's views, which ipywidgets marks as experimental: without it the argument is
    refused, and where no report comes the toggle stays off, for a click to switch on.
    """
    if not importlib.util.find_spec("ipywidgets"):
        raise ImportError("The console's widgets require `ipywidgets` to be installed.")
    import ipywidgets as widgets

    # Asked before anything is written to the apparatus. Without the counter the toggle
    # would stay off, and nothing would say that what was asked for is not happening.
    if (
        automatic_refresh
        and "_view_count" not in widgets.ToggleButton.class_trait_names()
    ):
        raise RuntimeError(
            "`automatic_refresh=True` relies on ipywidgets' count of a widget's views"
            " (`_view_count`), which this ipywidgets does not have. Leave the argument out,"
            " and switch `Automatic refresh` on by hand."
        )

    console = configure(machine, table)
    messages = widgets.Output()
    quiet = {"on": False}  # set while widgets are moved from here rather than by hand
    adopted = {"seen": machine.Get_Par(PAR__SEQUENCES__SEEN)}
    following = {"task": None}
    controls = {}

    def held():
        """The digits the program holds as wanted, entry by entry."""
        return [int(d) for d in machine.GetData_Long(DATA__WANTED, 1, len(table))]

    # The digits the widgets show, which the automatic refresh compares with those held.
    shown = {"digits": held()}

    def mark(control, unknown):
        if isinstance(control, widgets.ToggleButton):
            control.button_style = "warning" if unknown else ""
        else:
            control.style.handle_color = "orange" if unknown else None

    def show():
        """Moves the widgets to what the program holds, and returns the unknown variables."""
        adopted["seen"] = machine.Get_Par(PAR__SEQUENCES__SEEN)
        wanted = held()
        unknown = []
        quiet["on"] = True
        try:
            for name, value in zip(table["variable"], _values(table, wanted)):
                control = controls[name]
                if np.isnan(value):
                    unknown.append(name)
                else:
                    is_toggle = isinstance(control, widgets.ToggleButton)
                    control.value = bool(value) if is_toggle else value
                mark(control, np.isnan(value))
        finally:
            quiet["on"] = False
        shown["digits"] = wanted
        return unknown

    def refresh(_=None):
        messages.append_stdout(
            "Showing what the console holds. Unknown after the last run: {}.\n".format(
                ", ".join(show()) or "nothing"
            )
        )

    async def follow():
        try:
            while automatic.value:
                if machine.Get_Par(PAR__TOKEN) != console.token:
                    messages.append_stdout(
                        "The console has been configured again since this panel was, so"
                        " the automatic refresh has stopped.\n"
                    )
                    break
                # A run that left every entry as it was is noted too, so that the next move
                # does not catch up with it.
                if (
                    held() != shown["digits"]
                    or machine.Get_Par(PAR__SEQUENCES__SEEN) != adopted["seen"]
                ):
                    show()
                await asyncio.sleep(REFRESH__PERIOD)
        except Exception:
            # A task has nobody to raise to: its exception would surface when the task is
            # collected, if at all. So the traceback goes where the user looks, at once.
            messages.append_stderr(
                "The automatic refresh has stopped:\n" + traceback.format_exc()
            )
        finally:
            # However it ended, the toggle must not go on saying that the widgets follow.
            automatic.value = False

    def on_automatic(change):
        # A task switched off and on again within its period is still there, and goes on.
        if change["new"] and (following["task"] is None or following["task"].done()):
            following["task"] = asyncio.get_running_loop().create_task(follow())
        button.disabled = change["new"]

    def on_shown(change):
        # The first report only: a panel shown again, in a second output or after the page
        # is loaded again, must not undo a switch made by hand.
        if change["new"]:
            automatic.unobserve(on_shown, names="_view_count")
            automatic.value = True

    def observe(control, name):
        def on_change(change):
            if quiet["on"]:
                return
            if machine.Get_Par(PAR__SEQUENCES__SEEN) != adopted["seen"]:
                refresh()
            try:
                set_value(console, name, change["new"])
            except RuntimeError as refused:
                quiet["on"] = True
                try:
                    control.value = change["old"]
                finally:
                    quiet["on"] = False
                messages.append_stdout("{}: {}\n".format(name, refused))
                return
            # The widget shows this value already. Without the note, the automatic refresh
            # would move a slider under the hand to the nearest value its DAC holds.
            index, digits = _digits(console.table, name, change["new"])
            shown["digits"][index] = digits
            mark(control, False)

        control.observe(on_change, names="value")

    sliders, toggles = [], [[], [], []]
    for row in table.itertuples():
        unknown = wt_frame.isnull(row.default_value)
        if wt_frame.isnull(row.to_V):
            control = widgets.ToggleButton(
                value=False if unknown else bool(row.default_value),
                description=row.variable,
                layout=widgets.Layout(margin="20px 5px"),
            )
            group = {"shutter": 0, "AOM": 1}.get(row.variable.split("_", 1)[0], 2)
            toggles[group].append(control)
        else:
            control = widgets.FloatSlider(
                value=(
                    min(max(0.0, row.value__min), row.value__max)
                    if unknown
                    else row.default_value
                ),
                min=row.value__min,
                max=row.value__max,
                step=0.01,
                description="{}\n({})".format(
                    wt_variable.without_unit(row.variable),
                    wt_variable.unit(row.variable),
                ),
                orientation="vertical",
                continuous_update=continuous_update,
                layout=widgets.Layout(margin="20px 40px", height="300px"),
            )
            sliders.append(control)
        observe(control, row.variable)
        controls[row.variable] = control
        mark(control, unknown)

    button = widgets.Button(description="Refresh")
    button.on_click(refresh)
    automatic = widgets.ToggleButton(
        value=False,
        description="Automatic refresh",
        tooltip="Show the state a run leaves as soon as the console holds it",
    )
    automatic.observe(on_automatic, names="value")
    if automatic_refresh:
        # From 0 the notebook counts the toggle's views, and reports each; at None, the
        # default, it counts none.
        automatic._view_count = 0
        automatic.observe(on_shown, names="_view_count")

    return UI(
        widgets.VBox(
            [
                widgets.HBox(sliders),
                *[widgets.HBox(t) for t in toggles],
                widgets.HBox([button, automatic]),
                messages,
            ]
        ),
        console,
    )
