"""Trusted field meanings and size guidance, without unconfirmed source prose."""

from .experience_layout import optional_role_scope, stored_scope
from .latex_intake import plain_latex, scan_latex
from .presentation import presentation_context


def layout_context(template):
    spans = scan_latex(template.source)
    roles = [
        {
            "scope_id": stored_scope(template, span) or optional_role_scope(template.source, span),
            "employer": plain_latex(template.source[slice(*span.arguments[1])]),
            "period": plain_latex(template.source[slice(*span.arguments[0])]),
            "title": plain_latex(template.source[slice(*span.arguments[2])]),
        }
        for span in spans
        if span.command == "customcventry" and len(span.arguments) == 6
    ]
    bindings = []
    for binding in template.bindings:
        label = next(
            (
                plain_latex(template.source[slice(*span.arguments[0])]).rstrip(": ")
                for span in reversed(spans)
                if span.command == "textbf"
                and span.arguments
                and span.end <= binding.start
                and not template.source[span.end : binding.start].strip(" :\t\n")
            ),
            binding.id,
        )
        bindings.append(
            dict(
                id=binding.id,
                kind=binding.kind,
                scope_id=binding.scope_id,
                label=label,
                reference_characters=len(plain_latex(binding.original_text)),
            )
        )
    return dict(
        bindings=bindings,
        max_pages=template.metadata.max_pages,
        baseline_pages=template.baseline_pages,
        reference_content_characters=sum(b["reference_characters"] for b in bindings),
        role_headings=roles,
        presentation=presentation_context(template),
    )
