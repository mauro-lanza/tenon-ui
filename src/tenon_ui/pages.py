"""Settings pages (capabilities, layers, questions) as widgets that take a `CliRunner`, so any window can embed them.

Every write goes through the tenon CLI; the pages parse its `--json` output and never touch machine.yml.
"""

import json
from collections.abc import Callable

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QMenu, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from tenon_ui.process import READ_TIMEOUT_MS, WRITE_TIMEOUT_MS, CliResult, CliRunner
from tenon_ui.state import (EXIT_BUSY, UPDATE_MESSAGE, Capability, Explanation, Layer, Question, add_layer_args,
                            answer_args, explain_args, failure_message, listed_capabilities, parse_capabilities,
                            parse_explain, parse_layers, parse_questions, pin_args, remove_layer_args, schema_too_new,
                            selection_commands)


def show_failure(parent: QWidget | None, result: CliResult) -> None:
    """Busy (75) is a retry hint; every other failure shows the CLI's own text."""
    show = QMessageBox.information if result.code == EXIT_BUSY else QMessageBox.critical
    show(parent, "tenon", failure_message(result.code, result.err))


def read_failure(result: CliResult, parsed: object) -> str | None:
    """Status text for a read that did not yield rows: the CLI failure, the update hint, or a generic miss; None when it parsed."""
    if result.code != 0:
        return failure_message(result.code, result.err)
    if parsed is not None:
        return None
    try:
        too_new = schema_too_new(json.loads(result.out))
    except json.JSONDecodeError:
        too_new = False
    return UPDATE_MESSAGE if too_new else "Could not read the answer from tenon"


class ExplainDialog(QDialog):
    """Every definition of one key across the layers, winner first; disables and lock bypasses are marked."""

    def __init__(self, parent: QWidget | None, explanation: Explanation) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Where does '{explanation.key}' come from?")
        self.tree = QTreeWidget(columnCount=4)
        self.tree.setHeaderLabels(["Layer", "File", "Action", "Value"])
        self.tree.setRootIsDecorated(False)
        for match in explanation.matches:
            heading = QTreeWidgetItem([f"{match.kind} '{explanation.key}'", "", "", f"= {match.value}"])
            self.tree.addTopLevelItem(heading)
            for rank, definition in enumerate(match.definitions):
                action = definition.action + (" (winner)" if rank == 0 else "")
                row = QTreeWidgetItem([definition.layer, definition.file, action, definition.value])
                if definition.flagged:
                    for column in range(4):
                        row.setForeground(column, self.palette().link())
                heading.addChild(row)
            heading.setExpanded(True)
        for column in range(3):
            self.tree.resizeColumnToContents(column)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.tree)
        layout.addWidget(buttons)
        self.resize(760, 420)


def attach_explain(tree: QTreeWidget, runner: CliRunner, owner: QWidget) -> None:
    """Adds a 'Where does this come from?' context action to `tree`, keyed by the first column of the clicked row."""
    tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def on_menu(position: QPoint) -> None:
        item = tree.itemAt(position)
        if item is None:
            return
        menu = QMenu(tree)
        menu.addAction("Where does this come from?", lambda: runner.run(
            explain_args(item.text(0)), lambda result: on_explained(owner, result), owner, READ_TIMEOUT_MS))
        menu.exec(tree.viewport().mapToGlobal(position))

    tree.customContextMenuRequested.connect(on_menu)


def on_explained(owner: QWidget, result: CliResult) -> None:
    if result.code != 0:
        show_failure(owner, result)
        return
    explanation = parse_explain(result.out)
    problem = read_failure(result, explanation)
    if problem:
        QMessageBox.critical(owner, "tenon", problem)
    else:
        ExplainDialog(owner, explanation).exec()


class CapabilitiesPage(QWidget):
    """Checkbox per capability; Apply writes the selection diff through the CLI, then offers a run."""

    def __init__(self, runner: CliRunner, apply_now: Callable[[], None]) -> None:
        super().__init__()
        self.runner = runner
        self.apply_now = apply_now
        self.selected: set[str] = set()
        self.offerable: set[str] = set()
        self.queue: list[list[str]] = []

        self.filter = QLineEdit(placeholderText="Filter")
        self.filter.textChanged.connect(self.apply_filter)
        self.tree = QTreeWidget(columnCount=4)
        self.tree.setHeaderLabels(["Capability", "Description", "Layer", ""])
        self.tree.setRootIsDecorated(False)
        self.tree.itemChanged.connect(self.keep_unavailable_unticked)
        attach_explain(self.tree, runner, self)
        self.apply_button = QPushButton("Apply")
        self.apply_button.clicked.connect(self.save)
        note = QLabel("Deselecting a capability stops managing it; nothing is uninstalled.")
        self.status = QLabel("Loading\u2026")
        bottom = QHBoxLayout()
        bottom.addWidget(note, 1)
        bottom.addWidget(self.apply_button)
        layout = QVBoxLayout(self)
        for part in (self.filter, self.tree, self.status):
            layout.addWidget(part)
        layout.addLayout(bottom)

    def load(self) -> None:
        self.runner.run(["capabilities", "--json"], self.on_loaded, self, READ_TIMEOUT_MS)

    def on_loaded(self, result: CliResult) -> None:
        caps = parse_capabilities(result.out) if result.code == 0 else None
        problem = read_failure(result, caps)
        if problem:
            self.status.setText(problem)
        else:
            self.show_capabilities(caps)

    def show_capabilities(self, caps: list[Capability]) -> None:
        self.tree.clear()
        self.selected = {c.id for c in caps if c.selected}
        shown, hidden = listed_capabilities(caps)
        self.offerable = {c.id for c in shown if c.offerable}
        self.tree.blockSignals(True)
        for cap in shown:
            status = "active" if cap.active else ""
            item = QTreeWidgetItem([cap.id, cap.desc, cap.layer, status if cap.offerable else "Not available on this system"])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            if not cap.offerable:
                for column in range(4):
                    item.setForeground(column, self.palette().placeholderText())
            item.setCheckState(0, Qt.CheckState.Checked if cap.selected else Qt.CheckState.Unchecked)
            self.tree.addTopLevelItem(item)
        self.tree.blockSignals(False)
        for column in range(4):
            self.tree.resizeColumnToContents(column)
        self.status.setText(f"{len(shown)} capabilities" + (f", {hidden} for other systems hidden" if hidden else ""))
        self.apply_filter(self.filter.text())

    def keep_unavailable_unticked(self, item: QTreeWidgetItem) -> None:
        if item.text(0) not in self.offerable and item.checkState(0) is Qt.CheckState.Checked:
            self.tree.blockSignals(True)
            item.setCheckState(0, Qt.CheckState.Unchecked)
            self.tree.blockSignals(False)

    def apply_filter(self, text: str) -> None:
        needle = text.lower()
        for row in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(row)
            item.setHidden(bool(needle) and not any(needle in item.text(c).lower() for c in range(3)))

    def wanted(self) -> set[str]:
        items = (self.tree.topLevelItem(row) for row in range(self.tree.topLevelItemCount()))
        return {item.text(0) for item in items if item.checkState(0) is Qt.CheckState.Checked}

    def save(self) -> None:
        self.queue = selection_commands(self.selected, self.wanted(), self.offerable)
        self.apply_button.setEnabled(False)
        self.run_next()

    def run_next(self) -> None:
        if not self.queue:
            self.apply_button.setEnabled(True)
            self.load()
            answer = QMessageBox.question(self, "tenon", "Selection saved. Apply now?")
            if answer == QMessageBox.StandardButton.Yes:
                self.apply_now()
            return
        self.runner.run(self.queue.pop(0), self.on_command_finished, self, WRITE_TIMEOUT_MS)

    def on_command_finished(self, result: CliResult) -> None:
        if result.code != 0:
            show_failure(self, result)
            self.queue.clear()
            self.apply_button.setEnabled(True)
            self.load()
            return
        self.run_next()


class AddLayerDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add layer")
        self.name = QLineEdit()
        self.repo = QLineEdit(placeholderText="git URL or path")
        self.priority = QLineEdit(placeholderText="default: above the highest")
        self.ref = QLineEdit(placeholderText="default: the default branch")
        form = QFormLayout()
        for label, field in (("Name", self.name), ("Repository", self.repo), ("Priority", self.priority), ("Ref", self.ref)):
            form.addRow(label, field)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def args(self) -> list[str]:
        return add_layer_args(self.name.text().strip(), self.repo.text().strip(), self.priority.text().strip(),
                              self.ref.text().strip())


class LayersPage(QWidget):
    """The layers in machine.yml: add, pin and remove go through `tenon layers`; `changed` fires after each write."""

    changed = Signal()
    loaded = Signal()
    COLUMNS = ["Layer", "Repository", "Priority", "Ref", "Synced"]

    def __init__(self, runner: CliRunner) -> None:
        super().__init__()
        self.runner = runner
        self.layers: list[Layer] = []
        self.tree = QTreeWidget(columnCount=len(self.COLUMNS))
        self.tree.setHeaderLabels(self.COLUMNS)
        self.tree.setRootIsDecorated(False)
        self.status = QLabel("Loading\u2026")
        self.buttons = {text: QPushButton(text) for text in ("Add\u2026", "Pin\u2026", "Remove", "Refresh")}
        self.buttons["Add\u2026"].clicked.connect(self.add)
        self.buttons["Pin\u2026"].clicked.connect(self.pin)
        self.buttons["Remove"].clicked.connect(self.remove)
        self.buttons["Refresh"].clicked.connect(self.load)
        row = QHBoxLayout()
        row.addWidget(QLabel("Higher priority wins. Removing a layer also drops the answers and selections only it declared."), 1)
        for button in self.buttons.values():
            row.addWidget(button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.tree)
        layout.addWidget(self.status)
        layout.addLayout(row)

    def set_busy(self, busy: bool) -> None:
        for button in self.buttons.values():
            button.setEnabled(not busy)

    def load(self) -> None:
        self.runner.run(["layers", "list", "--json"], self.on_loaded, self, READ_TIMEOUT_MS)

    def on_loaded(self, result: CliResult) -> None:
        layers = parse_layers(result.out) if result.code == 0 else None
        problem = read_failure(result, layers)
        if problem:
            self.status.setText(problem)
        else:
            self.show_layers(layers)

    def show_layers(self, layers: list[Layer]) -> None:
        self.layers = layers
        self.tree.clear()
        for layer in layers:
            self.tree.addTopLevelItem(QTreeWidgetItem(
                [layer.name, layer.repo, str(layer.priority), layer.ref or "", "yes" if layer.synced else "no"]))
        for column in range(len(self.COLUMNS)):
            self.tree.resizeColumnToContents(column)
        self.status.setText(f"{len(layers)} layer(s)")
        self.loaded.emit()

    def chosen(self) -> Layer | None:
        row = self.tree.indexOfTopLevelItem(self.tree.currentItem()) if self.tree.currentItem() else -1
        return self.layers[row] if row >= 0 else None

    def write(self, args: list[str]) -> None:
        self.set_busy(True)
        self.runner.run(args, self.on_written, self, WRITE_TIMEOUT_MS)

    def on_written(self, result: CliResult) -> None:
        self.set_busy(False)
        if result.code != 0:
            show_failure(self, result)
        else:
            self.changed.emit()
        self.load()

    def add(self) -> None:
        dialog = AddLayerDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.write(dialog.args())

    def pin(self) -> None:
        layer = self.chosen()
        if layer is None:
            return
        ref, ok = QInputDialog.getText(self, "tenon", f"Pin {layer.name} to a tag, branch or commit (blank to unpin):",
                                       text=layer.ref or "")
        if ok:
            self.write(pin_args(layer.name, ref.strip()))

    def remove(self) -> None:
        layer = self.chosen()
        if layer is None:
            return
        text = f"Remove layer {layer.name}? Its cache and the answers and selections only it declares are dropped."
        if QMessageBox.question(self, "tenon", text) == QMessageBox.StandardButton.Yes:
            self.write(remove_layer_args(layer.name))


class QuestionsPage(QWidget):
    """The layers' questions with the current answers; editing one runs `tenon answer`, which validates it."""

    COLUMNS = ["Question", "Description", "Layer", "Answer"]

    def __init__(self, runner: CliRunner) -> None:
        super().__init__()
        self.runner = runner
        self.questions: list[Question] = []
        self.tree = QTreeWidget(columnCount=len(self.COLUMNS))
        self.tree.setHeaderLabels(self.COLUMNS)
        self.tree.setRootIsDecorated(False)
        self.tree.itemDoubleClicked.connect(lambda *_: self.edit())
        attach_explain(self.tree, runner, self)
        self.status = QLabel("Loading\u2026")
        self.edit_button = QPushButton("Edit\u2026")
        self.edit_button.clicked.connect(self.edit)
        row = QHBoxLayout()
        row.addWidget(QLabel("Changed answers apply on the next run."), 1)
        row.addWidget(self.edit_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.tree)
        layout.addWidget(self.status)
        layout.addLayout(row)

    def load(self) -> None:
        self.runner.run(["questions", "--json"], self.on_loaded, self, READ_TIMEOUT_MS)

    def on_loaded(self, result: CliResult) -> None:
        questions = parse_questions(result.out) if result.code == 0 else None
        problem = read_failure(result, questions)
        if problem:
            self.status.setText(problem)
        else:
            self.show_questions(questions)

    def show_questions(self, questions: list[Question]) -> None:
        self.questions = questions
        self.tree.clear()
        for question in questions:
            self.tree.addTopLevelItem(QTreeWidgetItem(
                [question.id, question.desc, question.layer, question.shown_answer]))
        for column in range(len(self.COLUMNS)):
            self.tree.resizeColumnToContents(column)
        self.status.setText(f"{len(questions)} question(s)")

    def chosen(self) -> Question | None:
        item = self.tree.currentItem()
        return self.questions[self.tree.indexOfTopLevelItem(item)] if item else None

    def edit(self) -> None:
        question = self.chosen()
        if question is None:
            return
        current = question.answer if question.answer is not None else question.default or ""
        prompt = question.desc or question.id
        if question.options or question.type == "bool":
            options = list(question.options) or ["true", "false"]
            value, ok = QInputDialog.getItem(self, "tenon", prompt, options,
                                             options.index(current) if current in options else 0, False)
        else:
            value, ok = QInputDialog.getText(self, "tenon", prompt, text=current)
        if ok:
            self.edit_button.setEnabled(False)
            self.runner.run(answer_args(question.id, value), self.on_answered, self, WRITE_TIMEOUT_MS)

    def on_answered(self, result: CliResult) -> None:
        self.edit_button.setEnabled(True)
        if result.code != 0:
            show_failure(self, result)
        self.load()
