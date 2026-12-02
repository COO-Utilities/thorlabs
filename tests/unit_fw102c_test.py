"""
Unit tests for the FW102C filter wheel controller.

The controller talks to the wheel over a TCP socket using a simple text
protocol: every command is echoed back, followed by an optional reply and a
'>' prompt, each separated by a carriage return. These tests replace the socket
with a small fake that speaks that protocol, so the whole stack from the public
methods down to the byte parsing is exercised without hardware.
"""
# pylint: disable=protected-access,redefined-outer-name
import socket
from collections import deque
from errno import EISCONN, ECONNREFUSED, ETIMEDOUT
from unittest.mock import MagicMock, call

import pytest

import fw102c
from fw102c import FilterWheelController

pytestmark = pytest.mark.unit


class FakeWheelSocket:  # pylint: disable=too-many-instance-attributes
    """A stand-in socket that answers like an FW102C."""

    def __init__(self):
        self.state = {
            "*idn": "THORLABS FW102C/FW212C Filter Wheel version 1.07",
            "pos": "1",
            "pcount": "6",
            "speed": "1",
            "trig": "1",
            "sensors": "0",
        }
        self.sent = []
        self.pending = b""
        self.blocking = True
        self.timeout = None
        self.timeouts = []
        # per-send overrides, used in order before normal behaviour resumes:
        # None = stay silent, bytes = send exactly these bytes
        self.script = deque()
        # optional overrides: command -> raw reply bytes
        self.raw_replies = {}
        # set to make set-commands ignored (state does not change)
        self.ignore_sets = set()

    # socket API used by the controller -----------------------------------
    def connect(self, _addr):
        """Accept every connection."""

    def setblocking(self, flag):
        """Record blocking mode (which also clears any timeout)."""
        self.blocking = flag
        self.timeout = None

    def settimeout(self, value):
        """Record the timeout set before each read."""
        self.timeout = value
        self.timeouts.append(value)

    def shutdown(self, _how):
        """Nothing to shut down."""

    def close(self):
        """Nothing to close."""

    def send(self, data):
        """Accept a command and queue the reply the wheel would send."""
        command = data.decode("utf-8").rstrip("\r")
        self.sent.append(command)
        if self.script:
            raw = self.script.popleft()
            if raw is not None:
                self.pending += raw
            return len(data)
        if command in self.raw_replies:
            self.pending += self.raw_replies[command]
            return len(data)
        if command.endswith("?"):
            key = command[:-1]
            self.pending += f"{command}\r{self.state[key]}\r>".encode()
        else:
            if "=" in command:
                key, value = command.split("=", 1)
                if key not in self.ignore_sets:
                    self.state[key] = value
            self.pending += f"{command}\r>".encode()
        return len(data)

    def recv(self, _size):
        """Hand back whatever is queued; raise like a real socket when empty."""
        if not self.pending:
            if not self.blocking:
                raise BlockingIOError
            raise socket.timeout("timed out")
        data, self.pending = self.pending, b""
        return data


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """The controller sleeps between commands; skip that in tests."""
    monkeypatch.setattr(fw102c.time, "sleep", lambda _s: None)


@pytest.fixture
def fake_sock(monkeypatch):
    """Patch socket creation so every new socket is the same fake."""
    sock = FakeWheelSocket()
    monkeypatch.setattr(fw102c.socket, "socket", lambda *a, **k: sock)
    return sock


@pytest.fixture
def wheel(fake_sock):  # pylint: disable=unused-argument
    """A connected controller backed by the fake socket."""
    dev = FilterWheelController(log=False)
    dev.connect("192.168.29.100", 10010)
    assert dev.is_connected()
    return dev


# --- construction and connection ----------------------------------------------

class TestConnection:
    """Connecting and disconnecting."""

    def test_initial_state(self):
        """A new controller is disconnected, uninitialized and status 0."""
        dev = FilterWheelController(log=False)
        assert dev.socket is None
        assert dev.is_connected() is False
        assert dev.initialized is False
        assert dev.limits == {}
        assert dev.get_status()[0] == 0

    def test_connect_stores_params(self, wheel):
        """A successful connection remembers host and port."""
        assert wheel.host == "192.168.29.100"
        assert wheel.port == 10010

    def test_connect_clears_stale_buffer(self, fake_sock):
        """Data sitting in the socket before connecting is drained."""
        fake_sock.pending = b"junk from a previous session>"
        dev = FilterWheelController(log=False)
        dev.connect("192.168.29.100", 10010)
        assert fake_sock.pending == b""
        assert fake_sock.blocking is True

    @pytest.mark.parametrize("params", [(10010, 10010), ("host", "10010"), ("host", None)])
    def test_connect_rejects_bad_params(self, fake_sock, params):
        """Invalid host/port leave the controller disconnected, no socket opened."""
        dev = FilterWheelController(log=False)
        dev.connect(*params)
        assert dev.is_connected() is False
        assert dev.socket is None
        assert fake_sock.sent == []

    def test_connect_refused(self, monkeypatch):
        """A refused connection reports an error and stays disconnected."""
        sock = MagicMock()
        sock.connect.side_effect = OSError(ECONNREFUSED, "Connection refused")
        monkeypatch.setattr(fw102c.socket, "socket", lambda *a, **k: sock)
        dev = FilterWheelController(log=False)
        dev.connect("127.0.0.1", 1)
        assert dev.is_connected() is False
        assert dev.get_status()[0] == -1
        sock.recv.assert_not_called()

    def test_connect_already_connected(self, monkeypatch):
        """EISCONN from the socket counts as connected."""
        sock = MagicMock()
        sock.connect.side_effect = OSError(EISCONN, "Already connected")
        sock.recv.side_effect = BlockingIOError
        monkeypatch.setattr(fw102c.socket, "socket", lambda *a, **k: sock)
        dev = FilterWheelController(log=False)
        dev.connect("127.0.0.1", 10010)
        assert dev.is_connected() is True

    def test_disconnect(self, wheel):
        """Disconnecting drops the socket and the connected flag."""
        wheel.disconnect()
        assert wheel.socket is None
        assert wheel.is_connected() is False

    def test_disconnect_socket_error(self, wheel, monkeypatch):
        """An OSError on shutdown still leaves a clean, disconnected state."""
        monkeypatch.setattr(wheel.socket, "shutdown",
                            MagicMock(side_effect=OSError(107, "not connected")))
        wheel.disconnect()
        assert wheel.socket is None
        assert wheel.is_connected() is False


# --- low level protocol --------------------------------------------------------

class TestProtocol:
    """_send_command / _issue_command parsing."""

    def test_query_returns_reply(self, wheel, fake_sock):
        """A query returns the middle field of the response."""
        assert wheel._send_command("pos?") == "1"
        assert fake_sock.sent[-1] == "pos?"

    def test_command_sends_carriage_return(self, wheel, monkeypatch):
        """Commands are terminated with a carriage return on the wire."""
        spy = MagicMock(wraps=wheel.socket.send)
        monkeypatch.setattr(wheel.socket, "send", spy)
        wheel._send_command("speed?")
        spy.assert_called_once_with(b"speed?\r")

    def test_set_command_returns_none(self, wheel, fake_sock):
        """A command without a reply returns None."""
        assert wheel._send_command("pos=3") is None
        assert fake_sock.state["pos"] == "3"

    def test_reply_arriving_in_pieces(self, wheel, monkeypatch):
        """A reply split across several recv() calls is reassembled."""
        chunks = [b"pos?\r", b"4", b"\r>"]
        monkeypatch.setattr(wheel.socket, "send", len)
        monkeypatch.setattr(wheel.socket, "recv", lambda _n: chunks.pop(0))
        assert wheel._send_command("pos?") == "4"

    def test_unexpected_field_count_raises(self, wheel, fake_sock):
        """A malformed reply is surfaced as an IOError from _send_command."""
        fake_sock.raw_replies["pos?"] = b"pos?\r>"
        with pytest.raises(IOError):
            wheel._send_command("pos?")

    def test_issue_command_unexpected_fields(self, wheel, fake_sock):
        """_issue_command itself raises ValueError on a malformed reply."""
        fake_sock.raw_replies["speed=1"] = b"speed=1\rCMD_NOT_DEFINED\r>"
        with pytest.raises(ValueError):
            wheel._issue_command("speed=1")

    def test_reconnects_when_disconnected(self, fake_sock):
        """Issuing a command while disconnected reconnects first."""
        dev = FilterWheelController(log=False)
        dev.connect("192.168.29.100", 10010)
        dev._set_connected(False)
        assert dev._send_command("pos?") == "1"
        assert dev.is_connected() is True
        assert fake_sock.sent == ["pos?"]

    def test_retries_after_send_failure(self, wheel, fake_sock, monkeypatch):
        """A socket error on send reconnects and retries the command."""
        real_send = fake_sock.send
        failures = [socket.error("broken pipe")]

        def flaky_send(data):
            if failures:
                raise failures.pop()
            return real_send(data)

        monkeypatch.setattr(fake_sock, "send", flaky_send)
        assert wheel._send_command("pos?") == "1"
        assert wheel.is_connected() is True

    def test_gives_up_after_three_send_failures(self, wheel, fake_sock, monkeypatch):
        """Three consecutive send failures raise rather than loop forever."""
        monkeypatch.setattr(fake_sock, "send",
                            MagicMock(side_effect=socket.error("broken pipe")))
        with pytest.raises(IOError):
            wheel._send_command("pos?")
        assert fake_sock.send.call_count == 3

    def test_retries_after_no_reply(self, wheel, fake_sock):
        """A command that gets no reply is sent again."""
        fake_sock.script.append(None)
        assert wheel._send_command("pos?") == "1"
        assert fake_sock.sent == ["pos?", "pos?"]

    def test_retries_after_partial_reply(self, wheel, fake_sock):
        """A reply cut off before the '>' prompt is dropped and the command resent."""
        fake_sock.script.append(b"pos?\r1")
        assert wheel._send_command("pos?") == "1"
        assert fake_sock.sent == ["pos?", "pos?"]

    def test_partial_reply_does_not_leak(self, wheel, fake_sock, monkeypatch):
        """Stale bytes from a timed-out reply are drained before the retry."""
        real_recv = fake_sock.recv
        calls = []

        def recv(size):
            calls.append(fake_sock.blocking)
            if len(calls) == 1:
                # first read: half a reply, then the line goes quiet
                return b"pos?\r"
            return real_recv(size)

        monkeypatch.setattr(fake_sock, "recv", recv)
        fake_sock.script.append(None)
        fake_sock.pending = b""
        # the late tail of the first reply shows up after the read times out
        real_settimeout = fake_sock.settimeout

        def settimeout(value):
            real_settimeout(value)
            if value is None and len(fake_sock.sent) == 1:
                fake_sock.pending = b"1\r>"

        monkeypatch.setattr(fake_sock, "settimeout", settimeout)
        assert wheel._send_command("pos?") == "1"
        assert fake_sock.sent == ["pos?", "pos?"]

    def test_retries_after_etimedout(self, wheel, fake_sock, monkeypatch):
        """ETIMEDOUT from recv is retried, not turned into a TypeError."""
        real_recv = fake_sock.recv
        errors = [OSError(ETIMEDOUT, "Connection timed out")]

        def recv(size):
            if errors and fake_sock.blocking:
                raise errors.pop()
            return real_recv(size)

        monkeypatch.setattr(fake_sock, "recv", recv)
        assert wheel._send_command("pos?") == "1"
        assert fake_sock.sent == ["pos?", "pos?"]

    def test_retries_after_connection_closed(self, wheel, fake_sock, monkeypatch):
        """An empty read (peer closed) ends the wait early and retries."""
        real_recv = fake_sock.recv
        closed = [True]

        def recv(size):
            if closed and fake_sock.blocking:
                closed.pop()
                return b""
            return real_recv(size)

        monkeypatch.setattr(fake_sock, "recv", recv)
        fake_sock.script.append(None)
        assert wheel._send_command("pos?") == "1"
        assert fake_sock.sent == ["pos?", "pos?"]

    def test_gives_up_after_three_silent_attempts(self, wheel, fake_sock):
        """A controller that never answers raises after three tries."""
        fake_sock.script.extend([None, None, None])
        with pytest.raises(IOError) as excinfo:
            wheel._send_command("pos?")
        assert isinstance(excinfo.value.__cause__, RuntimeError)
        assert fake_sock.sent == ["pos?"] * 3
        assert not wheel.lock.locked()

    def test_read_timeout_is_bounded(self, wheel, fake_sock):
        """Each read gets a finite timeout and the socket is left blocking."""
        wheel._send_command("pos?")
        reads = [t for t in fake_sock.timeouts if t is not None]
        assert reads and all(0 < t <= 1 for t in reads)
        assert fake_sock.timeout is None

    @pytest.mark.parametrize("command, limit", [("pos=2", 5), ("save", 5), ("pos?", 1)])
    def test_read_timeout_per_command(self, wheel, fake_sock, command, limit):
        """Moves and saves get a longer wait than ordinary commands."""
        wheel._issue_command(command)
        reads = [t for t in fake_sock.timeouts if t is not None]
        assert max(reads) == pytest.approx(limit, abs=0.1)

    def test_reconnect_failure_returns_none(self, wheel, fake_sock, monkeypatch):
        """If the socket cannot be reopened the command gives up with None."""
        monkeypatch.setattr(fake_sock, "send",
                            MagicMock(side_effect=socket.error("broken pipe")))
        monkeypatch.setattr(fake_sock, "connect",
                            MagicMock(side_effect=OSError(ECONNREFUSED, "refused")))
        assert wheel._send_command("pos=2") is None
        assert fake_sock.send.call_count == 1
        assert wheel.is_connected() is False

    def test_lock_released_after_error(self, wheel, fake_sock):
        """The command lock is not left held when a command fails."""
        fake_sock.raw_replies["pos?"] = b"garbage>"
        with pytest.raises(IOError):
            wheel._send_command("pos?")
        assert not wheel.lock.locked()

    def test_read_reply_not_implemented(self, wheel):
        """_read_reply is not used by this device."""
        assert wheel._read_reply() is NotImplemented


# --- initialization ------------------------------------------------------------

class TestInitialize:
    """initialize()"""

    def test_initialize_reads_revision_and_limits(self, wheel, fake_sock):
        """initialize() records the revision and the position limits."""
        assert wheel.initialize() is True
        assert wheel.initialized is True
        assert wheel.revision == fake_sock.state["*idn"]
        assert wheel.limits == {"1": (1, 6)}

    def test_initialize_no_save_when_settings_ok(self, wheel, fake_sock):
        """Nothing is written when speed and trigger are already correct."""
        wheel.initialize()
        assert "save" not in fake_sock.sent
        assert not any(c.startswith(("speed=", "trig=")) for c in fake_sock.sent)

    def test_initialize_fixes_speed_and_trigger(self, wheel, fake_sock):
        """Wrong speed / trigger are corrected and saved once."""
        fake_sock.state["speed"] = "0"
        fake_sock.state["trig"] = "0"
        wheel.initialize()
        assert "speed=1" in fake_sock.sent
        assert "trig=1" in fake_sock.sent
        assert fake_sock.sent.count("save") == 1
        assert fake_sock.sent.index("save") > fake_sock.sent.index("trig=1")

    def test_initialize_leaves_sensor_mode_alone(self, wheel, fake_sock):
        """initialize() reads but never changes the LED sensor mode."""
        wheel.initialize()
        assert "sensors?" in fake_sock.sent
        assert not any(c.startswith("sensors=") for c in fake_sock.sent)

    def test_initialize_12_position_wheel(self, wheel, fake_sock):
        """Limits follow the wheel's reported position count."""
        fake_sock.state["pcount"] = "12"
        wheel.initialize()
        assert wheel.limits == {"1": (1, 12)}


# --- position ---------------------------------------------------------------

class TestPosition:
    """get_pos() / set_pos() / get_limits()"""

    def test_get_pos(self, wheel, fake_sock):
        """get_pos() returns an int."""
        fake_sock.state["pos"] = "5"
        assert wheel.get_pos() == 5

    def test_get_pos_none(self, wheel, monkeypatch):
        """A missing reply gives None and an error status."""
        monkeypatch.setattr(wheel, "_send_command", lambda _c: None)
        assert wheel.get_pos() is None
        assert wheel.get_status()[0] == -1

    @pytest.mark.parametrize("target", [1, 3, 6, "4"])
    def test_set_pos_in_range(self, wheel, fake_sock, target):
        """Targets inside the limits move the wheel."""
        assert wheel.set_pos(target) is True
        assert fake_sock.state["pos"] == str(int(target))
        assert f"pos={int(target)}" in fake_sock.sent

    def test_set_pos_initializes_first(self, wheel, fake_sock):
        """set_pos() initializes an uninitialized controller."""
        assert wheel.initialized is False
        wheel.set_pos(2)
        assert wheel.initialized is True
        assert fake_sock.sent.index("*idn?") < fake_sock.sent.index("pos=2")

    def test_set_pos_skips_initialize_when_done(self, wheel, fake_sock):
        """An initialized controller goes straight to the move."""
        wheel.initialized = True
        wheel.limits = {"1": (1, 6)}
        wheel.set_pos(2)
        assert fake_sock.sent == ["pos=2", "pos?"]

    @pytest.mark.parametrize("target", [0, 7, -1, 100])
    def test_set_pos_out_of_range(self, wheel, fake_sock, target):
        """Targets outside the limits are refused without moving."""
        wheel.initialize()
        fake_sock.sent.clear()
        assert wheel.set_pos(target) is False
        assert fake_sock.sent == []
        assert wheel.get_status()[0] == -1

    def test_set_pos_not_a_number(self, wheel, fake_sock):
        """A non-numeric target is refused."""
        wheel.initialize()
        fake_sock.sent.clear()
        assert wheel.set_pos("three") is False
        assert fake_sock.sent == []

    def test_set_pos_did_not_arrive(self, wheel, fake_sock):
        """If the wheel ends up elsewhere set_pos() reports failure."""
        wheel.initialize()
        fake_sock.ignore_sets.add("pos")
        assert wheel.set_pos(4) is False
        assert wheel.get_status()[0] == -1

    def test_set_pos_error_response(self, wheel, fake_sock):
        """A reply to a move command is treated as an error."""
        wheel.initialize()
        fake_sock.raw_replies["pos=4"] = b"pos=4\rCommand error\r>"
        with pytest.raises((RuntimeError, IOError)):
            wheel.set_pos(4)

    def test_get_limits(self, wheel, fake_sock):
        """get_limits() reflects the position count."""
        fake_sock.state["pcount"] = "12"
        assert wheel.get_limits() == {"1": (1, 12)}

    def test_get_limits_none(self, wheel, monkeypatch):
        """No reply to pcount? gives None."""
        monkeypatch.setattr(wheel, "_send_command", lambda _c: None)
        assert wheel.get_limits() is None

    def test_set_pcount_sends_commands(self, wheel, fake_sock):
        """_set_pcount() writes then reads back the position count."""
        wheel._set_pcount(12)
        assert fake_sock.sent == ["pcount=12", "pcount?"]
        assert fake_sock.state["pcount"] == "12"

    def test_set_pcount_reports_success(self, wheel):
        """_set_pcount() returns True when the read-back matches."""
        assert wheel._set_pcount(12) is True

    def test_set_pcount_reports_failure(self, wheel, fake_sock):
        """_set_pcount() returns False when the wheel keeps its old count."""
        fake_sock.ignore_sets.add("pcount")
        assert wheel._set_pcount(12) is False
        assert wheel.get_status()[0] == -1


# --- position sensor LED ----------------------------------------------------

class TestLight:
    """get_light() / set_light()"""

    @pytest.mark.parametrize("mode, expected", [("0", False), ("1", True)])
    def test_get_light(self, wheel, fake_sock, mode, expected):
        """Sensor mode is mapped to a bool."""
        fake_sock.state["sensors"] = mode
        assert wheel.get_light() is expected

    def test_get_light_unexpected(self, wheel, fake_sock):
        """An unknown sensor mode gives None and an error status."""
        fake_sock.state["sensors"] = "2"
        assert wheel.get_light() is None
        assert wheel.get_status()[0] == -1

    @pytest.mark.parametrize("on, mode", [(True, "1"), (False, "0")])
    def test_set_light_round_trip(self, wheel, fake_sock, on, mode):
        """set_light() writes the mode, saves it and verifies it."""
        fake_sock.state["sensors"] = "1" if mode == "0" else "0"
        assert wheel.set_light(on) is True
        assert fake_sock.state["sensors"] == mode
        assert fake_sock.sent == [f"sensors={mode}", "save", "sensors?"]

    def test_set_light_not_applied(self, wheel, fake_sock):
        """If the read-back disagrees set_light() returns False."""
        fake_sock.ignore_sets.add("sensors")
        assert wheel.set_light(True) is False
        assert wheel.get_status()[0] == -1

    def test_set_light_error_response(self, wheel, monkeypatch):
        """A reply to the set command raises without saving."""
        mock_cmd = MagicMock(return_value="Command error")
        monkeypatch.setattr(wheel, "_send_command", mock_cmd)
        with pytest.raises(RuntimeError):
            wheel.set_light(True)
        assert mock_cmd.call_args_list == [call("sensors=1")]

    def test_sensor_mode_constants(self):
        """The class constants match the controller's sensor modes."""
        assert FilterWheelController.SENSORS_IDLE_OFF == 0
        assert FilterWheelController.SENSORS_ALWAYS_ON == 1
        assert FilterWheelController.SENSOR_MODES == {"0": False, "1": True}


# --- motion base stubs --------------------------------------------------------

class TestMotionStubs:  # pylint: disable=too-few-public-methods
    """The wheel has no loop or home; these report the trivial answer."""

    @pytest.mark.parametrize("method", ["close_loop", "is_loop_closed", "home", "is_homed"])
    def test_stub_returns_true(self, wheel, fake_sock, method):
        """Each stub returns True without talking to the wheel."""
        assert getattr(wheel, method)() is True
        assert fake_sock.sent == []
