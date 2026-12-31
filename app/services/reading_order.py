import math
from statistics import median

# All distances below are multiples of the typical word height on the page
MAX_WORD_GAP = 15      # Widest gap between two words on the same line
LINE_TOLERANCE = 0.8   # How far a word can sit above or below its line
COLUMN_GAP = 0.8       # Narrowest empty strip that can separate two columns
COLUMN_MIN_LINES = 4   # Lines that must have text on both sides of the strip


def text_in_reading_order(annotation):
    """
    Rebuild the lines of a page from the position of each word

    Google Cloud Vision often returns handwriting out of order. This puts the words back into
    lines, including on slanted, sideways and two-column pages.

    Args:
        annotation: The full_text_annotation of a Google Cloud Vision response

    Returns:
        str: The text, one written line per line ('' if there are no words)
    """
    words = _get_words(annotation)
    if not words:
        return ''
    height = median(word['height'] for word in words)
    return '\n'.join(
        ' '.join(word['text'] for word in line)
        for line in _order_lines(words, height, max_splits=2)
    )


def _get_words(annotation):
    """Return each word with its position, turned so that the text runs from left to right"""
    found = []
    for page in annotation.pages:
        for block in page.blocks:
            for paragraph in block.paragraphs:
                text, first = '', None
                for word in paragraph.words:
                    corners = [(v.x, v.y) for v in word.bounding_box.vertices]
                    if len(corners) != 4 or not word.symbols:
                        continue
                    first = first or corners
                    last = corners
                    text += ''.join(symbol.text for symbol in word.symbols)
                    # Google splits "can't" and "end." into parts, with no break between them
                    if word.symbols[-1].property.detected_break.type_:
                        found.append((text, first, last))
                        text, first = '', None
                if text:
                    found.append((text, first, last))

    # Corners start at the top left of the word as it is read, so they show the text's direction
    dx = sum(last[1][0] - first[0][0] + last[2][0] - first[3][0] for _, first, last in found)
    dy = sum(last[1][1] - first[0][1] + last[2][1] - first[3][1] for _, first, last in found)
    angle = -math.atan2(dy, dx)
    cos, sin = math.cos(angle), math.sin(angle)

    def turn(point):
        return point[0] * cos - point[1] * sin, point[0] * sin + point[1] * cos

    words = []
    for text, first, last in found:
        top_left, bottom_left = turn(first[0]), turn(first[3])
        top_right, bottom_right = turn(last[1]), turn(last[2])
        words.append({
            'text': text,
            'left': (top_left[0] + bottom_left[0]) / 2,
            'right': (top_right[0] + bottom_right[0]) / 2,
            'left_y': (top_left[1] + bottom_left[1]) / 2,
            'right_y': (top_right[1] + bottom_right[1]) / 2,
            'height': (abs(bottom_left[1] - top_left[1]) + abs(bottom_right[1] - top_right[1])) / 2 + 0.001,
        })
    return words


def _order_lines(words, height, max_splits):
    """Return the lines from top to bottom, reading the left column before the right one"""
    if not words:
        return []
    lines = _group_into_lines(words, height)
    columns = _find_columns(lines, height) if max_splits else None
    if not columns:
        return lines

    start, end, x = columns
    inside = [word for line in lines[start:end] for word in line]
    parts = [
        [word for line in lines[:start] for word in line],
        [word for word in inside if word['right'] < x],
        [word for word in inside if word['left'] > x],
        [word for line in lines[end:] for word in line],
    ]
    return [line for part in parts for line in _order_lines(part, height, max_splits - 1)]


def _group_into_lines(words, height):
    """Join each word to the line that ends closest to it, following the line's slant"""
    lines = []
    for word in sorted(words, key=lambda w: w['left']):
        best_line, best_cost = None, None
        for line in lines:
            end, recent = line[-1], line[-3:]
            slant = (end['right_y'] - recent[0]['left_y']) / max(end['right'] - recent[0]['left'], 3 * height)
            slant = max(-0.35, min(0.35, slant))
            gap = word['left'] - end['right']
            expected_y = end['right_y'] + slant * max(0, min(gap, 4 * height))
            offset = abs(word['left_y'] - expected_y)
            size = max(min(word['height'], end['height']), 0.6 * height)
            if -size < gap < MAX_WORD_GAP * height and offset < LINE_TOLERANCE * size:
                cost = offset + 0.05 * max(gap, 0)
                if best_cost is None or cost < best_cost:
                    best_line, best_cost = line, cost
        if best_line is None:
            lines.append([word])
        else:
            best_line.append(word)
    return sorted(lines, key=lambda line: sum(w['left_y'] + w['right_y'] for w in line) / len(line))


def _find_columns(lines, height):
    """Find the longest run of lines with an empty strip down it. Returns (start, end, x) or None"""
    best = None
    for start in range(len(lines)):
        spans = []
        for end in range(start + 1, len(lines) + 1):
            spans = sorted(spans + [(w['left'], w['right']) for w in lines[end - 1]])
            strips, right = [], spans[0][1]
            for span_left, span_right in spans[1:]:
                if span_left - right >= COLUMN_GAP * height:
                    strips.append((right + span_left) / 2)
                right = max(right, span_right)
            if not strips:
                break
            for x in strips:
                if (best is None or end - start > best[1] - best[0]) and _is_column_break(lines[start:end], x):
                    best = (start, end, x)
    return best


def _is_column_break(lines, x):
    """Check that both sides of x hold running text, not just a margin or a list of single words"""
    left = [sum(w['right'] < x for w in line) for line in lines]
    right = [sum(w['left'] > x for w in line) for line in lines]
    left_lines, right_lines = sum(n > 0 for n in left), sum(n > 0 for n in right)
    return (
        sum(a > 0 and b > 0 for a, b in zip(left, right)) >= COLUMN_MIN_LINES
        and min(left_lines, right_lines) >= len(lines) / 2
        and sum(left) >= 2 * left_lines
        and sum(right) >= 2 * right_lines
    )
