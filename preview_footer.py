"""Render progress text with Telegram's native compact text styles."""
from html import escape


def _image_text(renderer, tokens, index, options, env):
    """Keep image references readable without emitting preview media blocks."""
    token = tokens[index]
    label = renderer.renderInlineAsText(token.children or [], options, env) or '图片'
    source = token.attrGet('src') or ''
    text = label if not source or source == label else label + ' (' + source + ')'
    return escape(text, quote=False)


def render_footer_markdown(markdown):
    return _render_progress_markdown(markdown, 'footer', media_as_text=True)


def render_compact_process(markdown, *, include_structure_only=False):
    # H6 uses the client's primary text color at its smallest heading size.
    return _render_progress_markdown(markdown, 'h6', media_as_text=False,
                                     include_structure_only=include_structure_only)


def _render_progress_markdown(markdown, paragraph_tag, *, media_as_text, include_structure_only=False):
    """Render ordinary paragraphs while leaving structured blocks intact."""
    from markdown_it import MarkdownIt

    parser = MarkdownIt('commonmark', {
        'html': False, 'linkify': False, 'typographer': False, 'breaks': True,
    }).enable(['table', 'strikethrough'])
    if media_as_text:
        parser.add_render_rule('image', _image_text)
    env = {}
    tokens = parser.parse(markdown, env)
    if not media_as_text and any(child.type == 'image' for token in tokens for child in token.children or ()):
        return None
    styled = False
    for token in tokens:
        if token.type in ('paragraph_open', 'paragraph_close') and token.level == 0:
            token.tag = paragraph_tag
            styled = True
        elif token.type in ('thead_open', 'thead_close', 'tbody_open', 'tbody_close'):
            # Telegram supports table/tr/th/td, without these HTML wrappers.
            token.hidden = True
        elif token.type in ('th_open', 'td_open'):
            style = token.attrs.pop('style', '')
            alignment = style.removeprefix('text-align:').strip(' ;')
            if alignment in ('left', 'center', 'right'):
                token.attrSet('align', alignment)
    if not media_as_text and not styled and not include_structure_only:
        return None
    return parser.renderer.render(tokens, parser.options, env)
