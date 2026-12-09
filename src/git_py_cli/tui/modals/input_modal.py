"""Generic single- or two-field input modal dialog."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static


@dataclass(frozen=True)
class InputFieldSpec:
    """Definition of one field in :class:`InputModal`."""

    key: str
    label: str
    value: str = ""
    placeholder: str = ""
    required: bool = True


class InputModal(ModalScreen[dict[str, str] | None]):
    """Modal prompting the user for one or more text fields."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        title: str,
        fields: list[InputFieldSpec],
        *,
        subtitle: str = "",
        submit_label: str = "OK",
        cancel_label: str = "Cancel",
        validator: Callable[[dict[str, str]], str | None] | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._subtitle = subtitle
        self._fields = fields
        self._submit_label = submit_label
        self._cancel_label = cancel_label
        self._validator = validator

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box input-modal"):
            yield Label(self._title, classes="modal-title")
            if self._subtitle:
                yield Static(self._subtitle, classes="modal-subtitle")
            for idx, spec in enumerate(self._fields):
                yield Label(spec.label, classes="field-label")
                yield Input(
                    value=spec.value,
                    placeholder=spec.placeholder,
                    id=f"input-field-{idx}",
                )
            yield Static("", id="input-error", classes="modal-error")
            with Horizontal(classes="modal-buttons"):
                yield Button(self._cancel_label, id="cancel-btn", variant="default")
                yield Button(self._submit_label, id="submit-btn", variant="primary")

    def on_mount(self) -> None:
        if self._fields:
            self.query_one("#input-field-0", Input).focus()

    def _collect(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for idx, spec in enumerate(self._fields):
            values[spec.key] = self.query_one(f"#input-field-{idx}", Input).value.strip()
        return values

    def _try_submit(self) -> None:
        values = self._collect()
        error_widget = self.query_one("#input-error", Static)
        for spec in self._fields:
            if spec.required and not values[spec.key]:
                error_widget.update(f"Field '{spec.label}' cannot be empty.")
                return
        if self._validator is not None:
            err = self._validator(values)
            if err:
                error_widget.update(err)
                return
        error_widget.update("")
        self.dismiss(values)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # Pressing Enter on the last field submits; otherwise advance focus.
        for idx in range(len(self._fields)):
            if event.input.id == f"input-field-{idx}":
                if idx + 1 < len(self._fields):
                    self.query_one(f"#input-field-{idx + 1}", Input).focus()
                else:
                    self._try_submit()
                return

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "submit-btn":
            self._try_submit()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)
