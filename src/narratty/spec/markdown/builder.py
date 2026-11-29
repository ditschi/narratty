"""The blocks of the selected sections, one by one, to scenes."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from narratty.spec.markdown.actions import (
    CommandBlock,
    SceneDraft,
    check_placeholders,
    runs,
    wait,
    write_file,
)
from narratty.spec.markdown.directives import (
    COMMENT_KINDS,
    RUN_KEYS,
    BlockOptions,
    Directive,
    overlay_value,
    run_options,
)
from narratty.spec.markdown.kinds import VISUALS, is_shell, is_terminal, is_visual, kind, takes_lead
from narratty.spec.markdown.parse import FOOTNOTE, Block, Code, Comment, Dropped, Heading, Image, Table, Text
from narratty.spec.markdown.shell import split_commands
from narratty.spec.markdown.source import fail
from narratty.spec.markdown.speech import spoken_text
from narratty.spec.markdown.views import ViewBuilder
from narratty.spec.markdown.writer import id_part


class Builder(ViewBuilder):
    """Hands each block to the method for its kind."""

    def add(self, blocks: list[Block]) -> None:
        self.skip_rest = None
        for block in blocks:
            if self.skipping_rest(block):
                continue
            if self.waiting is not None and not self.continues(block):
                lead = self.take_block_lead() if takes_lead(block) else None
                self.finish_waiting()
                self.put_back(lead)
            self.check_pending(block)
            self.dispatch(block)
            if not isinstance(block, Comment):
                self.previous = block
        if self.waiting is not None:
            self.finish_waiting()
        self.check_pending(None)
        self.flush()

    def dispatch(self, block: Block) -> None:
        """Hand ``block`` to the method for its kind."""
        if isinstance(block, Heading) and self.skip:
            self.skip = False
            self.heading(block, shown=False)
            self.note(block, None, "heading: left out by a skip comment (no overlay)")
        elif isinstance(block, Heading):
            self.heading(block)
        elif isinstance(block, Comment):
            self.comment(block)
        elif isinstance(block, Dropped):
            self.dropped(block)
        elif self.skip:
            self.skip = False
            if isinstance(block, Table):
                self.table = None
            self.slide = self.run = None
            self.note(block, None, f"{kind(block)}: left out by a skip comment")
        else:
            self.content(block)

    def continues(self, block: Block) -> bool:
        """Whether ``block`` belongs to the text after a ``say: after`` block."""
        if isinstance(block, (Text, Dropped)) or self.skip:
            return True
        if isinstance(block, Comment):
            directive = Directive.parse(block)
            return directive is None or directive.kind in ("say", "skip")
        return False

    def finish_waiting(self) -> None:
        """The scene of a ``say: after`` block, with the text after it as its narration."""
        assert self.waiting is not None
        draft, self.waiting = self.waiting, None
        if self.spoken:
            draft = replace(draft, extra={**draft.extra, "narration_start": "after_actions"})
        self.scene(draft)

    def check_pending(self, block: Block | None) -> None:
        """Comments waiting for the next block must get one they apply to (None: section end)."""
        if isinstance(block, (Comment, Dropped)):
            return
        if self.link is not None and block is not None:
            self.open_link(block)
        self.check_applies(block)

    def check_applies(self, block: Block | None) -> None:
        """The pending table, slide and run comments must apply to ``block``."""
        if self.table is not None and not isinstance(block, Table):
            raise self.table[0].error("the next block is not a table")
        if self.slide is not None and not is_visual(block):
            raise self.slide[0].error(f"the next block is not {VISUALS}")
        if self.run is not None and not is_shell(block):
            raise self.run[0].error("the next block is not a shell or console block")

    def skipping_rest(self, block: Block) -> bool:
        """Whether a skip-rest comment leaves ``block`` out (it notes why)."""
        if self.skip_rest is None:
            return False
        if isinstance(block, Heading) and block.level <= self.skip_rest:
            self.skip_rest = None
            return False
        if not (isinstance(block, Comment) and Directive.parse(block) is None):
            self.note(block, None, f"{kind(block)}: left out by a skip-rest comment")
        return True

    def dropped(self, block: Dropped) -> None:
        why = block.why
        if block.what == FOOTNOTE:
            inline = self.entry.footnotes == "inline"
            why = "spoken after the sentence that refers to it" if inline else "not spoken (footnotes: skip)"
        self.note(block, None, f"{block.what}: {why}")

    def content(self, block: Block) -> None:
        if isinstance(block, Text):
            self.text(block)
        elif isinstance(block, Code):
            self.code(block)
        elif isinstance(block, Image):
            self.show_image(block)
        elif isinstance(block, Table):
            self.show_table(block)

    # ── headings and text ──

    def heading(self, block: Heading, *, shown: bool = True) -> None:
        self.flush()
        self.diagram = self.held = None
        self.section, self.count, self.level = id_part(block.slug), 0, block.level
        self.title = block.title
        # Overlays of headings that got no scene give way to this one.
        self.overlays = [
            (level, action) for level, action in self.overlays if level is None or level < block.level
        ]
        if self.clears_at(block):
            self.clear(block, f"heading: clears the screen (clear_on: {self.entry.clear_on})")
        self.heading_overlay(block, shown)

    def clears_at(self, block: Heading) -> bool:
        """Whether ``block`` clears the screen (``clear_on``), with something on it to clear."""
        clear_on = self.entry.clear_on
        if clear_on is None or block.level > clear_on:
            return False
        return any(not scene.data.get("hidden") for scene in self.scenes)

    def heading_overlay(self, block: Heading, shown: bool) -> None:
        """The heading's overlay, or its part of the breadcrumb (``heading_overlays``)."""
        settings = self.entry.heading_overlays
        if settings is None or block.level > settings.levels:
            return
        self.trail = {level: title for level, title in self.trail.items() if level < block.level}
        if not shown:
            return
        if settings.breadcrumb and block.level >= 2:
            self.trail[block.level] = block.title
        else:
            style = f"heading-{min(block.level, 4)}"
            self.overlays.append((block.level, {"overlay": {"text": block.title, "style": style}}))

    def text(self, block: Text) -> None:
        if self.narration == "all":
            self.spoken.append(spoken_text(block, self.entry))
            self.unassigned.append((block, "paragraph: spoken"))
        else:
            self.note(block, None, "paragraph: not spoken (narration: none)")

    # ── comments ──

    def comment(self, block: Comment) -> None:
        directive = Directive.parse(block)
        if directive is None:
            return  # an ordinary comment
        handler = self.comment_handlers().get(directive.kind)
        if handler is None:
            raise fail(
                block.file,
                block.line,
                f"unknown narratty comment {directive.kind!r}; expected one of {', '.join(COMMENT_KINDS)}",
            )
        handler(directive)

    def comment_handlers(self) -> dict[str, Callable[[Directive], None]]:
        return {
            "skip": self.skip_comment,
            "skip-rest": self.skip_rest_comment,
            "say": self.say_comment,
            "overlay": self.overlay_comment,
            "spec": self.spec_comment,
            "browser": self.browser_comment,
            "pause": self.pause,
            "table": self.table_comment,
            "slide": self.slide_comment,
            "focus": self.focus_comment,
            "hidden": self.hidden_comment,
            "run": self.run_comment,
            "clear": self.clear_comment,
        }

    def skip_comment(self, directive: Directive) -> None:
        self.skip = True

    def skip_rest_comment(self, directive: Directive) -> None:
        self.skip_rest = self.level or 6  # before the first heading: up to any heading
        self.note(directive.block, None, "skip-rest comment: the rest of the section is left out")

    def say_comment(self, directive: Directive) -> None:
        self.spoken.append(" ".join(directive.body.split()))
        self.unassigned.append((directive.block, "say comment: spoken"))

    def overlay_comment(self, directive: Directive) -> None:
        self.overlays.append((None, {"overlay": overlay_value(directive)}))
        self.unassigned.append((directive.block, "overlay comment"))

    def spec_comment(self, directive: Directive) -> None:
        self.note(directive.block, None, "spec comment: used when the doc is built on its own")

    def hidden_comment(self, directive: Directive) -> None:
        block = directive.block
        commands = split_commands(directive.body)
        check_placeholders(commands, block, 0)
        scene_id = self.next_id(None)
        self.emit(block, {"id": scene_id, "hidden": True, "actions": runs(commands)})
        self.note(block, scene_id, f"hidden comment: {len(commands)} command(s), not shown")

    def clear_comment(self, directive: Directive) -> None:
        if directive.body:
            raise directive.error(f"takes no value, got {directive.body!r}")
        self.flush()  # the text before it stays with the screen it was written for
        self.clear(directive.block, "clear comment: clears the screen")

    def run_comment(self, directive: Directive) -> None:
        self.run = (directive, run_options(directive.options(RUN_KEYS), directive.origin))

    # ── code blocks ──

    def code(self, block: Code) -> None:
        attrs = BlockOptions.of(block)
        if "show" in attrs.words:
            self.show_code(attrs)
            return
        if is_terminal(block):
            self.leave_slides()
        if block.lang == "mermaid":
            attrs.check_none()
            self.show_diagram(block)
        elif is_shell(block):
            run = self.run[1] if self.run is not None else {}
            self.run = None
            self.commands(attrs, run | attrs.run_options())
        elif block.title:
            attrs.check_unkeyed()
            self.file(attrs)
        else:
            self.untitled(attrs)

    def leave_slides(self) -> None:
        """A command or file block: an image never covers it, a slide held to the next block ends."""
        if self.image:
            self.flush_view()
        if self.held is not None and self.held[1] == "next-block":
            self.held = None

    def untitled(self, attrs: BlockOptions) -> None:
        """A block without a title in a language that does not run: a code slide with prose slides."""
        block = attrs.block
        if self.entry.prose != "slides":
            if not block.lang:
                self.note(block, None, "code block: left out (no language)")
            else:
                self.note(
                    block, None, f'{block.lang} block: left out (no title; add a title or narratty="show")'
                )
            return
        attrs.check_unkeyed()
        self.show_code(attrs.shown())

    def commands(self, attrs: BlockOptions, run: dict[str, Any]) -> None:
        block = attrs.block
        shell = CommandBlock.of(attrs, run, self.entry)
        actions, how = shell.actions()
        self.text_before(shell)
        extra = {"expect_exit": "failure"} if "expect-failure" in attrs.words else {}
        draft = SceneDraft(block, self.next_id(block), actions, extra)
        how += self.place_commands(shell, draft)
        self.note(block, draft.scene_id, f"{block.lang} block: {len(shell.commands)} command(s), {how}")

    def text_before(self, shell: CommandBlock) -> None:
        """The text before a shown block: spoken first on its own (``say: after``), else maybe on slides."""
        if shell.hidden:
            return
        if shell.say == "after":
            self.flush()
        else:
            self.prose_before()

    def place_commands(self, shell: CommandBlock, draft: SceneDraft) -> str:
        """Add the scene of a shell or console block (or keep it for the text after it); how, for the note."""
        if shell.hidden:
            self.emit(
                draft.block, {"id": draft.scene_id, "hidden": True, "actions": draft.actions, **draft.extra}
            )
            return ", not shown"
        self.diagram = None
        if shell.say == "after":
            self.waiting = draft
            self.after = len(self.spoken)
            return ", the text after it is spoken once it has finished"
        how = ""
        if shell.say == "before" and self.types_after_text():
            draft.actions.insert(0, {"hold": "auto"})
            how = ", typed once the text before it is spoken"
        self.scene(draft)
        return how

    def types_after_text(self) -> bool:
        """Whether a block told before its commands waits for the text (no timelapse)."""
        return bool(self.spoken) and "timelapse" not in self.defaults

    def file(self, attrs: BlockOptions) -> None:
        block, options = attrs.block, attrs.words
        assert block.title is not None
        if extra := sorted(options - {"hidden"}):
            raise attrs.error(f"{extra[0]!r} only applies to shell and console blocks")
        if "hidden" not in options:
            self.prose_before()
        scene_id = self.next_id(block)
        write = {"run": write_file(block.title, block.content)}
        self.emit(
            block,
            {"id": f"{scene_id}-write", "hidden": True, "typing_speed_ms": 1, "actions": [write, wait()]},
        )
        if "hidden" in options:
            self.note(block, f"{scene_id}-write", f"{block.lang} block: writes {block.title}, not shown")
            return
        actions: list[dict[str, Any]] = []
        if self.entry.file_titles:
            actions.append({"overlay": {"text": block.title, "style": "file"}})
        actions += [{"run": f"cat {shlex.quote(block.title)}"}, wait()]
        self.diagram = None
        self.scene(SceneDraft(block, scene_id, actions))
        self.note(block, scene_id, f"{block.lang} block: writes and shows {block.title}")
