"""Bounded offline renderers for common Mermaid diagrams and LaTeX documents."""

import html
import re
from collections import defaultdict, deque


def _svg_text(x, y, value):
    return f'<text x="{x}" y="{y}" text-anchor="middle">{html.escape(value[:100])}</text>'


def _svg(width, height, elements, title):
    return (f'<div class="diagram"><svg xmlns="http://www.w3.org/2000/svg" role="img" '
            f'aria-label="{title}" viewBox="0 0 {width} {height}" width="{width}" height="{height}">'
            '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
            'markerHeight="7" orient="auto-start-reverse"><path d="M0 0l10 5-10 5Z" fill="currentColor"/>'
            '</marker></defs>' + ''.join(elements) + '</svg></div>')


def _edge(x1, y1, x2, y2, label, dashed=False, arrow=True):
    line = f'M{x1},{y1} L{x2},{y2}' if (x1, y1) != (x2, y2) else f'M{x1},{y1} c64,-35 64,35 0,0'
    style = ' stroke-dasharray="5 4"' if dashed else ''
    marker = ' marker-end="url(#arrow)"' if arrow else ''
    return f'<path d="{line}" fill="none" stroke="currentColor"{style}{marker}/>' + (
        _svg_text((x1+x2)//2, (y1+y2)//2-6, label) if label else '')


_NODE = re.compile(r'(\[\*\]|[\w.-]+?)(?=\s|--|==|-\.-|[\[({]|$)'
                   r'(?:\s*(\(\([^()\n]*\)\)|\[[^\]\n]*\]|\([^()\n]*\)|\{[^}\n]*\}))?')
_ARROW = re.compile(r'\s*(?:--\s+(.{1,100}?)\s+)?(-->|---|==>|-\.->|--)\s*(?:\|([^|]*)\|\s*)?')


def _graph(lines, direction, state):
    nodes, edges = {}, []

    def node(match, terminal=False):
        key, shape = match.groups()
        if key == '[*]':
            key, shape = ('end', '(结束)') if terminal else ('start', '(开始)')
        if shape:
            nodes[key] = (shape.strip('[](){}" '), shape[0])
        else:
            nodes.setdefault(key, (key, '(' if state else '['))
        return key

    for line in lines:
        if len(nodes) >= 100 or len(edges) >= 200:
            break
        alias = re.fullmatch(r'state\s+"([^"]+)"\s+as\s+([\w.-]+)', line)
        if alias:
            nodes[alias[2]] = (alias[1], '(')
            continue
        if line.startswith(('subgraph ', 'classDef ', 'style ', 'direction ', 'click ')) or line in ('end', '}'):
            continue
        first = _NODE.match(line)
        if not first:
            continue
        key, pos = node(first), first.end()
        while (arrow := _ARROW.match(line, pos)) and len(edges) < 200:
            target = _NODE.match(line, arrow.end())
            if not target:
                break
            other = node(target, terminal=True)
            label = arrow[1] or arrow[3] or ''
            tail = line[target.end():].strip()
            if state and tail.startswith(':'):
                label = tail[1:].strip()
            edges.append((key, other, label, arrow[2]))
            key, pos = other, target.end()
    if not nodes:
        return ''
    # Put acyclic branches at their deepest predecessor's level. Cycles still
    # get a finite layout, with their original back edges visible.
    outgoing, degree, level = defaultdict(list), dict.fromkeys(nodes, 0), dict.fromkeys(nodes, 0)
    for a, b, _, _ in edges:
        if a != b:
            outgoing[a].append(b)
            degree[b] += 1
    ready = deque(key for key in nodes if not degree[key])
    visited = set()
    while len(visited) < len(nodes):
        if not ready:
            ready.append(next(key for key in nodes if key not in visited))
        key = ready.popleft()
        if key in visited:
            continue
        visited.add(key)
        for other in outgoing[key]:
            if other not in visited:
                level[other] = max(level[other], level[key]+1)
                degree[other] -= 1
                if degree[other] <= 0:
                    ready.append(other)
    horizontal = direction in ('LR', 'RL')
    positions, counts = {}, defaultdict(int)
    for key, rank in level.items():
        slot = counts[rank]
        counts[rank] += 1
        if direction in ('RL', 'BT'):
            rank = max(level.values()) - rank
        col, row = (rank, slot) if horizontal else (slot, rank)
        positions[key] = (92 + col*210, 40 + row*102)
    elements = []
    for a, b, label, arrow in edges:
        x1, y1 = positions[a]
        x2, y2 = positions[b]
        if a == b:
            x1 = x2 = x1+65
        elif (horizontal and x1 != x2) or y1 == y2:
            delta = 65 if x2 > x1 else -65
            x1, x2 = x1+delta, x2-delta
        else:
            delta = 21 if y2 > y1 else -21
            y1, y2 = y1+delta, y2-delta
        elements.append(_edge(x1, y1, x2, y2, label, '.' in arrow, arrow != '---'))
    for key, (label, shape) in nodes.items():
        x, y = positions[key]
        outline = (f'<polygon points="{x-65},{y} {x},{y-21} {x+65},{y} {x},{y+21}"/>' if shape == '{' else
                   f'<rect x="{x-65}" y="{y-21}" width="130" height="42" rx="{21 if shape == "(" else 8}"/>')
        elements.append(f'<g class="diagram-node"><title>{html.escape(label)}</title>{outline}'
                        + _svg_text(x, y+5, label[:15] + ('…' if len(label) > 15 else '')) + '</g>')
    return _svg(max(x for x, _ in positions.values())+115, max(y for _, y in positions.values())+45,
                elements, '状态图' if state else '流程图')


def _sequence(lines):
    actors, messages = {}, []
    for line in lines:
        participant = re.fullmatch(r'(?:participant|actor)\s+([\w.-]+)(?:\s+as\s+(.+))?', line)
        if participant:
            actors[participant[1]] = participant[2] or participant[1]
        msg = re.fullmatch(r'([\w.]+)\s*(--?>>?|--?[)x])\s*[+-]?([\w.]+)\s*:\s*(.*)', line)
        if msg:
            a, arrow, b, label = msg.groups()
            actors.setdefault(a, a)
            actors.setdefault(b, b)
            messages.append((a, b, label, '--' in arrow))
        if len(actors) >= 40 or len(messages) >= 160:
            break
    if not actors:
        return ''
    height = 85 + 54*len(messages)
    xs = {key: 84+idx*175 for idx, key in enumerate(actors)}
    elements = []
    for key, x in xs.items():
        elements += [f'<rect x="{x-64}" y="7" width="128" height="32" rx="6"/>', _svg_text(x, 28, actors[key]),
                     f'<path d="M{x},39 V{height-10}" stroke="currentColor" stroke-dasharray="4 5"/>']
    for i, (a, b, label, dashed) in enumerate(messages):
        elements.append(_edge(xs[a], 76+i*54, xs[b], 76+i*54, label, dashed))
    return _svg(max(xs.values())+90, height, elements, '时序图')


def mermaid_html(source):
    lines = [line.strip() for line in re.split(r'[;\r\n]+', source[:100_000], maxsplit=1000)
             if line.strip() and not line.lstrip().startswith('%%')]
    if lines:
        header = lines.pop(0).split()
        if header[0] == 'sequenceDiagram':
            return _sequence(lines)
        if header[0] in ('flowchart', 'graph', 'stateDiagram', 'stateDiagram-v2'):
            return _graph(lines, header[1] if len(header) > 1 else 'TD', header[0].startswith('state'))
    return ''


_SYMBOLS = dict(zip(
    'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega '
    'Gamma Delta Theta Lambda Xi Pi Sigma Phi Psi Omega sum prod int infty times cdot pm le leq ge geq neq approx to rightarrow partial nabla'.split(),
    'αβγδεζηθικλμνξοπρστυφχψωΓΔΘΛΞΠΣΦΨΩ∑∏∫∞×·±≤≤≥≥≠≈→→∂∇',
))


def _math(source, display=False):
    tokens = re.findall(r'\\[a-zA-Z]+|\\.|[0-9]+(?:\.[0-9]+)?|[^\s]', source[:8000])
    pos = 0

    def atom(depth):
        nonlocal pos
        if depth > 36:
            raise ValueError("math nesting limit")
        if pos >= len(tokens):
            return '<mrow/>'
        token = tokens[pos]
        pos += 1
        if token == '{':
            value = row(depth+1)
            if pos < len(tokens) and tokens[pos] == '}':
                pos += 1
            return value
        if token in (r'\frac', r'\dfrac', r'\tfrac'):
            return f'<mfrac>{atom(depth+1)}{atom(depth+1)}</mfrac>'
        if token == r'\sqrt':
            return f'<msqrt>{atom(depth+1)}</msqrt>'
        name = token.lstrip('\\')
        value = _SYMBOLS.get(name, name)
        tag = 'mn' if value[:1].isdigit() else 'mi' if value.isalpha() else 'mo'
        return f'<{tag}>{html.escape(value)}</{tag}>'

    def row(depth):
        nonlocal pos
        parts = []
        while pos < len(tokens) and tokens[pos] != '}':
            base = atom(depth)
            scripts = {}
            while pos < len(tokens) and tokens[pos] in ('_', '^'):
                key = tokens[pos]
                pos += 1
                scripts[key] = atom(depth+1)
            if len(scripts) == 2:
                base = f'<msubsup>{base}{scripts["_"]}{scripts["^"]}</msubsup>'
            elif scripts:
                tag = 'msub' if '_' in scripts else 'msup'
                base = f'<{tag}>{base}{next(iter(scripts.values()))}</{tag}>'
            parts.append(base)
        return '<mrow>' + ''.join(parts) + '</mrow>'

    try:
        result = row(0)
    except ValueError:
        result = '<mtext>' + html.escape(source[:8000]) + '</mtext>'
    mode = 'block' if display else 'inline'
    return f'<math xmlns="http://www.w3.org/1998/Math/MathML" display="{mode}">{result}</math>'


_LATEX_PART = re.compile(
    r'\\(title|section|subsection)\*?\{([^{}\n]+)\}|\\begin\{tabular\}\{[^}]*\}(.*?)\\end\{tabular\}|'
    r'\\begin\{(equation\*?|align\*?|displaymath)\}(.*?)\\end\{\4\}|'
    r'\$\$(.*?)\$\$|\\\[(.*?)\\\]|\\\((.*?)\\\)|(?<!\\)\$([^$\n]+)\$', re.S)


def latex_html(source):
    text = re.sub(r'(?<!\\)%[^\n]*', '', source[:100_000])
    text = re.sub(r'\\(?:documentclass|usepackage)(?:\[[^\]]*\])?\{[^}]*\}|'
                  r'\\(?:begin|end)\{document\}|\\maketitle|\\hline', '', text)

    def render(value, tables=True):
        parts, pos = [], 0
        for match in _LATEX_PART.finditer(value):
            parts.append(html.escape(value[pos:match.start()]))
            heading, title, table, env, formula, dollars, brackets, parens, inline = match.groups()
            if heading:
                tag = 'h3' if heading == 'subsection' else 'h2'
                parts.append(f'<{tag}>{html.escape(title)}</{tag}>')
            elif table is not None and tables:
                rows = []
                for line in re.split(r'\\\\', table)[:240]:
                    if line.strip():
                        cells = re.split(r'(?<!\\)&', line)[:40]
                        rows.append('<tr>' + ''.join('<td>' + render(cell.strip(), False) + '</td>' for cell in cells) + '</tr>')
                parts.append('<table>' + ''.join(rows) + '</table>')
            elif env and env.startswith('align'):
                parts.extend(_math(line.replace('&', ''), True) for line in re.split(r'\\\\', formula) if line.strip())
            else:
                math_text = next((x for x in (formula, dollars, brackets, parens, inline) if x is not None), '')
                parts.append(_math(math_text, parens is None and inline is None))
            pos = match.end()
        parts.append(html.escape(value[pos:]))
        return ''.join(parts)

    return '<div class="latex-document">' + render(text) + '</div>'
