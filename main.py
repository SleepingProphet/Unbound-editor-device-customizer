# main.py — entry point

import sys
import threading

from PyQt6.QtWidgets import QApplication

from hid_layer import SpeedEditor, Key, JogMode
import app as application
import config as cfg
import overlay as overlay_mod
import platform_layer
from layer_runtime import LayerRuntime
from actions import hotkey as hotkey_action
from actions import system as system_action


def main():
    qt_app = QApplication(sys.argv)
    qt_app.setStyle("Fusion")
    qt_app.setQuitOnLastWindowClosed(False)   # the window can be closed; Quit exits (tray / Settings)

    window = application.MainWindow()
    window.show()

    config = window._config
    signals = window.get_signals()

    # Runtime layer state: focus-matched base layer + manual push stack (see layer_runtime.py)
    runtime = LayerRuntime(config, signals.layer_runtime_changed.emit)

    # Toggle-hold state: button_name → keys_str currently latched
    _toggle_holds: dict = {}

    # Dial override: None = normal (use layer config), else {"mode": ..., "app": ..., "sensitivity": ...}
    _dial_override: dict | None = None

    def _set_dial_override(mode: str, app: str = "", sensitivity: int = 100):
        nonlocal _dial_override
        if mode == "normal":
            _dial_override = None
            print('[dial] reset to normal')
        else:
            _dial_override = {"mode": mode, "app": app, "sensitivity": sensitivity}
            print(f'[dial] override → mode={mode!r} app={app!r} sensitivity={sensitivity}')

    _current_layer = runtime.current
    _push_layer = runtime.push
    _pop_layer = runtime.pop

    # Track which keys are currently held (avoid repeat firing)
    _held = set()

    def on_key(keys):
        nonlocal _held
        pressed = {k.name for k in keys}
        newly_released = _held - pressed
        newly_pressed  = pressed - _held
        _held = pressed

        for key_name in newly_released:
            application.dispatch(key_name, config, _current_layer(),
                                 on_push=_push_layer, on_pop=_pop_layer,
                                 is_release=True)

        for key_name in newly_pressed:
            press_layer = _current_layer()   # a Layer: Push below changes it; the overlay needs this one
            action = cfg.get_button(config, key_name, press_layer)
            print(f'[key] {key_name} → {action}  (layer={press_layer})')
            if action.get("action") == cfg.ACTION_TOGGLE_HOLD:
                keys_str = action.get("keys", "")
                if key_name in _toggle_holds:
                    print(f'[toggle] unlatch {keys_str!r}')
                    hotkey_action.release_keys(_toggle_holds.pop(key_name))
                else:
                    print(f'[toggle] latch {keys_str!r}')
                    hotkey_action.press_keys(keys_str)
                    _toggle_holds[key_name] = keys_str
            elif action.get("action") == cfg.ACTION_DIAL_MODE:
                mode = action.get("mode", "normal")
                # Toggle off if already active, otherwise switch to new mode
                if mode != "normal" and _dial_override and _dial_override.get("mode") == mode:
                    _set_dial_override("normal")
                    signals.dial_mode_changed.emit("", "")
                else:
                    _set_dial_override(mode, action.get("app", ""), action.get("sensitivity", 100))
                    signals.dial_mode_changed.emit(mode, key_name)
            else:
                application.dispatch(key_name, config, _current_layer(),
                                     on_push=_push_layer, on_pop=_pop_layer)
            signals.button_pressed.emit(key_name, press_layer)
            window.refresh_button_colors()

    import time

    _JOG_MODE_NAMES = {
        JogMode.RELATIVE:          "jog",
        JogMode.ABSOLUTE:          "shuttle",
        JogMode.RELATIVE_2:        "scroll",
        JogMode.ABSOLUTE_DEADZERO: "shuttle",
    }
    _last_shuttle_fire = [0.0]
    _jog_accum = {"jog": 0, "shuttle": 0, "scroll": 0}

    def _fire_dial(mode_name, direction):
        sign = 1 if direction == "right" else -1
        source = _dial_override if _dial_override else cfg.get_dial_default(config, _current_layer())
        dial_action = source.get("action") or source.get("mode")
        if dial_action in overlay_mod.DIAL_ACTION_NAMES:
            label = overlay_mod.DIAL_ACTION_NAMES[dial_action]
            if dial_action == "app_vol" and source.get("app"):
                label += f" ({source['app']})"
            signals.dial_turned.emit(mode_name, direction, label)
        if dial_action == "sys_vol":
            system_action.adjust_master_volume(sign * system_action.VOL_STEP)
        elif dial_action == "app_vol":
            system_action.adjust_app_volume(source.get("app", ""), sign * system_action.VOL_STEP)
        elif dial_action == "brightness":
            system_action.adjust_brightness(sign * system_action.BRIGHT_STEP)

    def on_jog(mode, value):
        if value == 0:
            return
        mode_name = _JOG_MODE_NAMES.get(mode, "jog")

        # Throttle shuttle (absolute position fires continuously while held)
        if mode_name == "shuttle":
            now = time.time()
            if now - _last_shuttle_fire[0] < 0.08:
                return
            _last_shuttle_fire[0] = now

        # Get sensitivity and hw_mode from override action or dial default
        source = _dial_override if _dial_override else cfg.get_dial_default(config, _current_layer())
        hw_mode = source.get("hw_mode", "Jog").lower()
        if hw_mode != mode_name:
            return
        sensitivity = source.get("sensitivity", 100)

        if sensitivity == 0:
            return  # dial disabled for this mapping

        # Map sensitivity 0-100 → threshold (ticks per action): 100→1, 1→20
        threshold = max(1, round(20 * (100 - sensitivity) / 100))

        _jog_accum[mode_name] += 1 if value > 0 else -1

        if _jog_accum[mode_name] >= threshold:
            _jog_accum[mode_name] -= threshold
            _fire_dial(mode_name, "right")
        elif _jog_accum[mode_name] <= -threshold:
            _jog_accum[mode_name] += threshold
            _fire_dial(mode_name, "left")

    _se = None

    def hid_thread():
        nonlocal _se
        while True:
            try:
                se = SpeedEditor()
                _se = se
                print('[HID] Device connected.')
                signals.device_status.emit('Connected')
                se.on_key = on_key
                se.on_jog = on_jog
                se.authenticate()
                se.run()
            except OSError as e:
                print(f'[HID] Device not found, retrying in 3s… ({e})')
                signals.device_status.emit('Not connected — retrying…')
            except Exception as e:
                print(f'[HID] Error: {e}')
                signals.device_status.emit(f'Error: {e}')
            finally:
                try:
                    if _se:
                        _se.close()
                except Exception:
                    pass
                _se = None
            time.sleep(3)

    t = threading.Thread(target=hid_thread, daemon=True)
    t.start()

    # Foreground-app watcher: its own thread, never touches the HID thread.
    focus_watcher = platform_layer.FocusWatcher(platform_layer.get_foreground_app, runtime.on_focus)
    focus_watcher.start()

    exit_code = qt_app.exec()
    focus_watcher.stop()
    if _se:
        _se.close()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
