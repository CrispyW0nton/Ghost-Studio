"""Live, non-destructive ModernGL viewport look controls."""

from __future__ import annotations

from dataclasses import replace

from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modkit.look_presets import BUILTINS, DEFAULT, ViewportLookSettings, load_presets, save_preset
from src.core.rendering.renderer_settings import RendererSettings
from src.gui.modkit import ui


class LookPanel(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.setObjectName("LookPanel")
        self.look = self._current_look()
        self.presets = dict(BUILTINS)
        self._controls: dict[str, QtWidgets.QWidget] = {}
        self._values: dict[str, QtWidgets.QLabel] = {}
        self._scales: dict[str, float] = {}
        self._groups: dict[str, QtWidgets.QWidget] = {}
        self._cards: dict[str, ui.Card] = {}
        self._loading = False
        self._before = False
        self._preset_generation = 0
        self._apply_timer = QtCore.QTimer(self, interval=30, singleShot=True)
        self._apply_timer.timeout.connect(self._apply)
        self._save_timer = QtCore.QTimer(self, interval=400, singleShot=True)
        self._save_timer.timeout.connect(self._persist)

        body, header = ui.page_layout(self, "Viewport look")
        self.state = ui.label("", "muted", wrap=True)
        header.addWidget(self.state, 1)
        self.before = ui.button("Hold for before", tip="Hold to preview the original renderer; release to restore your look.")
        self.before.setObjectName("LookBeforeAfter")
        self.before.pressed.connect(self._start_before)
        self.before.released.connect(self._end_before)
        QtWidgets.QApplication.instance().applicationStateChanged.connect(self._application_state)
        header.addWidget(self.before)
        header.addWidget(ui.button("Reset", self._reset, tip="Turn off every additional look effect."))

        self.list = QtWidgets.QListWidget()
        self.list.setObjectName("LookPresets")
        self.list.currentItemChanged.connect(self._choose_preset)
        self.save = ui.button("Save preset…", self._save_preset, primary=True, tip="Save a new reusable look as JSON.")
        self.save.setObjectName("LookSavePreset")
        self.search = ui.search("Search presets", self._filter)
        left = ui.panel(self.search, self.save, self.list, title="Presets")

        ao = self._card("Ambient occlusion", "ao_enabled", "Depth-based contact shading")
        self._slider(ao, "ao_strength", "Intensity", 0, 2, 0.01, "Amount of contact darkening")
        self._slider(ao, "ao_radius", "Radius (m)", 0.05, 3, 0.05, "World-space neighborhood sampled around each surface")

        aa = self._card("Edge smoothing", "fxaa_enabled", "FXAA")
        self._slider(aa, "fxaa_strength", "Strength", 0, 1, 0.01, "Blend between the original color and edge-filtered color")

        reflections = self._card("Reflections", "reflections_enabled", "Screen-space reflections")
        self._slider(reflections, "reflection_strength", "Strength", 0, 1, 0.01,
                     "Blend the reflected scene into the surface color")
        self._slider(reflections, "reflection_roughness_limit", "Roughness limit", 0, 1, 0.01,
                     "Limit reflections based on variation in the depth-derived surface normal")
        self._slider(reflections, "reflection_distance", "Distance (m)", 1, 100, 1,
                     "Maximum distance to search for reflected geometry")

        grade = self._card("Color grade", "grade_enabled", "Color grading")
        self._slider(grade, "exposure", "Exposure (EV)", -3, 3, 0.05, "Brighten or darken in stops")
        self._slider(grade, "contrast", "Contrast", 0.5, 1.5, 0.01, "Contrast around middle gray")
        self._slider(grade, "saturation", "Saturation", 0, 2, 0.01, "0 is grayscale; 1 preserves the original saturation")
        self._color(grade, "tint", "Tint", "Choose a grading tint color")
        self._slider(grade, "tint_strength", "Tint strength", 0, 1, 0.01, "How much tint is mixed into the image")
        self._slider(grade, "vignette", "Vignette", 0, 1, 0.01, "Darken the image toward its edges")
        self._toggle(grade, "film_tone_map", "Film tone curve", "Apply a filmic display-referred tone curve")

        fog = self._card("Atmosphere", "fog_enabled", "Distance and height fog")
        self._color(fog, "fog_color", "Fog color", "Choose the atmospheric scattering color")
        self._slider(fog, "distance_density", "Distance density", 0, 0.3, 0.005, "Extinction per world unit. Zero disables distance fog.")
        self._slider(fog, "height_density", "Height density", 0, 0.3, 0.005, "Extinction of the low-lying fog layer")
        self._slider(fog, "height_base", "Base height (m)", -20, 20, 0.25, "World Z below which the fog is densest")
        self._slider(fog, "height_falloff", "Height falloff", 0.05, 3, 0.05, "Higher values concentrate fog nearer the base height")

        time = self._card("Sun and sky", "time_enabled", "Time of day")
        self._slider(time, "time_hours", "Local time (h)", 0, 24, 0.25, "0/24 midnight, 6 sunrise, 12 noon, 18 sunset")
        time.addWidget(ui.label("Changes preview lighting and sky only, not authored lights or baked lightmaps.", "muted", wrap=True))

        shafts = self._card("Light shafts", "shafts_enabled", "Screen-space sun rays")
        self._slider(shafts, "shafts_strength", "Strength", 0, 1, 0.01, "Radial scatter from the projected sun; visible only when the sun faces the camera")
        shafts.addWidget(ui.label("Depth masks the rays; rotate toward the sun to see the effect.", "muted", wrap=True))

        cards = self._cards
        image = self._scroll(cards["reflections_enabled"], cards["ao_enabled"], cards["fxaa_enabled"], cards["grade_enabled"])
        world = self._scroll(cards["fog_enabled"], cards["time_enabled"], cards["shafts_enabled"])
        body.addWidget(ui.splitter(left, ui.panel(image, title="Image"), ui.panel(world, title="Lighting and atmosphere"),
                                   sizes=(250, 650, 600)), 1)
        body.addWidget(ui.label("Editor preview · ModernGL, realistic mode only · No game or scene files are modified.", "muted", wrap=True))
        self._refresh_list()
        self._refresh_controls()

    def _viewport(self):
        return getattr(self.ctx.main_window, "viewport", None)

    def _current_settings(self) -> RendererSettings:
        viewport = self._viewport()
        settings = getattr(viewport, "_renderer_settings", None)
        if isinstance(settings, RendererSettings):
            return settings
        return RendererSettings.from_settings(getattr(self.ctx.main_window, "settings_data", {}))

    def _current_look(self) -> ViewportLookSettings:
        live = self._current_settings().look
        if isinstance(live, ViewportLookSettings):
            return live
        stored = (getattr(self.ctx.main_window, "settings_data", {}) or {}).get("renderer") or {}
        look = stored.get("look")
        return ViewportLookSettings.from_dict({**(look if isinstance(look, dict) else {}), **live.to_dict()})

    def _card(self, title: str, key: str, toggle: str) -> QtWidgets.QVBoxLayout:
        card = ui.Card(title, self)
        self._cards[key] = card
        self._toggle(card.body, key, toggle, f"Enable {title.lower()} in the editor preview")
        host = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        card.body.addWidget(host)
        self._groups[key] = host
        return layout

    @staticmethod
    def _scroll(*cards: QtWidgets.QWidget) -> QtWidgets.QScrollArea:
        host = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 4, 0)
        for card in cards:
            layout.addWidget(card)
        layout.addStretch(1)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setWidget(host)
        return scroll

    def _toggle(self, layout, key: str, text: str, tip: str) -> None:
        checkbox = QtWidgets.QCheckBox(text)
        checkbox.setObjectName(f"look_{key}")
        checkbox.setToolTip(tip)
        checkbox.toggled.connect(lambda value: self._change(key, value))
        self._controls[key] = checkbox
        layout.addWidget(checkbox)

    def _slider(self, layout, key: str, text: str, low: float, high: float, step: float, tip: str) -> None:
        row = QtWidgets.QHBoxLayout()
        row.addWidget(ui.label(text))
        value = ui.label("", "mono")
        slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        slider.setObjectName(f"look_{key}")
        slider.setAccessibleName(text)
        slider.setRange(round(low / step), round(high / step))
        slider.setToolTip(tip)
        slider.valueChanged.connect(lambda index: self._change(key, index * step))
        self._controls[key], self._values[key], self._scales[key] = slider, value, step
        row.addWidget(slider, 1)
        row.addWidget(value)
        layout.addLayout(row)

    def _color(self, layout, key: str, text: str, tip: str) -> None:
        row = QtWidgets.QHBoxLayout()
        row.addWidget(ui.label(text))
        row.addStretch(1)
        swatch = ui.button("", lambda: self._choose_color(key), tip=tip)
        swatch.setObjectName(f"look_{key}")
        swatch.setAccessibleName(text)
        self._controls[key] = swatch
        row.addWidget(swatch)
        layout.addLayout(row)

    def _choose_color(self, key: str) -> None:
        initial = QtGui.QColor.fromRgbF(*getattr(self.look, key))
        value = QtWidgets.QColorDialog.getColor(initial, self, "Choose preview color")
        if value.isValid():
            self._change(key, (value.redF(), value.greenF(), value.blueF()))

    def _refresh_controls(self) -> None:
        self._loading = True
        try:
            for key, control in self._controls.items():
                value = getattr(self.look, key)
                if isinstance(control, QtWidgets.QCheckBox):
                    control.setChecked(value)
                elif isinstance(control, QtWidgets.QSlider):
                    control.setValue(round(value / self._scales[key]))
                    self._values[key].setText(f"{value:.3f}".rstrip("0").rstrip("."))
                else:
                    control.setText(QtGui.QColor.fromRgbF(*value).name().upper())
            for key, host in self._groups.items():
                host.setEnabled(getattr(self.look, key))
        finally:
            self._loading = False
        self._refresh_state()

    def _refresh_state(self) -> None:
        item = self.list.currentItem()
        if item is not None and self.presets.get(item.text()) == self.look:
            name = item.text()
        else:
            name = next((name for name, look in self.presets.items() if look == self.look), "Custom")
            with QtCore.QSignalBlocker(self.list):
                self.list.setCurrentItem(None)
        count = sum(bool(getattr(self.look, key)) for key in self._groups)
        viewport = self._viewport()
        if viewport is None:
            detail = "No viewport connected"
        elif getattr(getattr(viewport, "_gpu_renderer", None), "backend_id", self._current_settings().backend.value) != "modern_gl":
            detail = "ModernGL required"
        else:
            detail = f"{count} effect{'s' if count != 1 else ''} enabled"
        self.state.setText("Before · Original renderer" if self._before else f"{name} · {detail}")

    def _change(self, key: str, value: object) -> None:
        if self._loading:
            return
        self.look = replace(self.look, **{key: value})
        self._refresh_controls()
        self._apply_timer.start()
        self._save_timer.start()

    def _set_look(self, look: ViewportLookSettings) -> None:
        self.look = look
        self._refresh_controls()
        self._apply_timer.start()
        self._save_timer.start()

    def _reset(self) -> None:
        self._set_look(DEFAULT)
        self._refresh_list()

    def _apply(self) -> None:
        viewport = self._viewport()
        if viewport is not None:
            try:
                viewport.set_renderer_settings(replace(self._current_settings(), look=DEFAULT if self._before else self.look))
            except Exception as exc:
                self.ctx.toast(f"Could not apply look: {exc}", "error")

    def _persist(self) -> None:
        window = self.ctx.main_window
        values = getattr(window, "settings_data", None)
        if isinstance(values, dict):
            values.setdefault("renderer", {})["look"] = self.look.to_dict()
            path = getattr(window, "settings_path", None)
            if path is not None:
                try:
                    from src.gui.qt_lib.dialogs.qt_settings_dialog import save_settings

                    save_settings(path, values)
                except Exception as exc:
                    self.ctx.toast(f"Could not save renderer settings: {exc}", "error")

    def _start_before(self) -> None:
        self._apply_timer.stop()
        self._before = True
        self._apply()
        self._refresh_state()

    def _end_before(self) -> None:
        if self._before:
            self._before = False
            self._apply()
            self._refresh_state()

    def _application_state(self, state: QtCore.Qt.ApplicationState) -> None:
        if state != QtCore.Qt.ApplicationState.ApplicationActive:
            self._end_before()

    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        self._end_before()
        if self._apply_timer.isActive():
            self._apply_timer.stop()
            self._apply()
        if self._save_timer.isActive():
            self._save_timer.stop()
            self._persist()
        super().hideEvent(event)

    def _refresh_list(self) -> None:
        selected = self.list.currentItem().text() if self.list.currentItem() else ""
        with QtCore.QSignalBlocker(self.list):
            self.list.clear()
            self.list.addItems(list(self.presets))
            match = None
            for index, (name, look) in enumerate(self.presets.items()):
                item = self.list.item(index)
                item.setToolTip("Built-in look" if name in BUILTINS else "User preset")
                if look == self.look and (match is None or name == selected):
                    match = item
            self.list.setCurrentItem(match)
        self._filter(self.search.text())
        self._refresh_state()

    def _filter(self, text: str) -> None:
        for i in range(self.list.count()):
            item = self.list.item(i)
            item.setHidden(text.casefold() not in item.text().casefold())

    def _choose_preset(self, item, _previous) -> None:
        if item is not None:
            self._set_look(self.presets[item.text()])

    def on_shown(self) -> None:
        if not self._apply_timer.isActive() and not self._before:
            self.look = self._current_look()
            self._refresh_controls()
            if self.look.reflections_enabled and not isinstance(self._current_settings().look, ViewportLookSettings):
                self._apply_timer.start()
        directory = self.ctx.saved_dir("LookPresets")
        self._preset_generation += 1
        generation = self._preset_generation

        def done(result) -> None:
            if generation != self._preset_generation:
                return
            self.presets, errors = result
            self._refresh_list()
            if errors:
                self.ctx.toast(f"Some look presets could not load: {errors[0]}", "warning")

        self.ctx.run_task("Load look presets", lambda: load_presets(directory), done)

    def _save_preset(self) -> None:
        name, accepted = QtWidgets.QInputDialog.getText(self, "Save look preset", "Preset name")
        if not accepted:
            return
        directory = self.ctx.saved_dir("LookPresets")
        look = self.look
        self.save.setEnabled(False)

        def done(path) -> None:
            self.save.setEnabled(True)
            self.ctx.toast(f"Saved look: {path.stem}", "success")
            self.on_shown()

        def failed(message: str) -> None:
            self.save.setEnabled(True)
            self.ctx.toast(message, "error")

        self.ctx.run_task("Save look preset", lambda: save_preset(directory, name, look), done, failed)
