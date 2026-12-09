#!/usr/bin/env python3
"""Ротация PLAN.md / STATUS.md в архив (дословно, сверху архива). Вызывает worker на Старте и Финише.
Использование: rotate_chain.py [<chain_dir>]   (по умолчанию .llm/chain от cwd)
PLAN.md: пункты-списки (`- ` в начале строки, с продолжениями — строки с отступом/пустые не-заголовок),
  чей ПЕРВЫЙ 200-символьный фрагмент содержит ✓ / ВЫПОЛНЕН / ОТМЕН / ~~ — уходят в history/plan_archive.md.
  Если после этого PLAN > PLAN_MAX (25 КБ) — предупреждение в stdout (сжать руками).
STATUS.md: остаётся шапка + первые STATUS_KEEP (10) пунктов `- **`; остальные — в history/status_archive.md.
"""
import re, sys, datetime
from pathlib import Path
PLAN_MAX = 25000; STATUS_KEEP = 10
MARK = re.compile(r'✓|ВЫПОЛНЕН|ОТМЕН|~~')

def blocks(lines):
    """делит на (is_item, [строки]); пункт = строка '- ' + следующие строки с отступом"""
    out = []
    for l in lines:
        if l.startswith('- '):
            out.append([True, [l]])
        elif out and out[-1][0] and (l.startswith(' ') ) :
            out[-1][1].append(l)
        else:
            out.append([False, [l]])
    return out

def put_archive(path, title, moved):
    if not moved: return
    old = path.read_text() if path.exists() else ''
    path.write_text(f'## {title}\n' + '\n'.join(moved) + '\n\n' + old)

def view(d, line):
    """PLAN.md для линии `line` (A/B/C) в stdout: чужие пункты/разделы `[X→…]` — одной строкой с номером. Файл не меняется."""
    skip = False; n = 1
    for isit, ls in blocks((d/'PLAN.md').read_text().split('\n')):
        head = ls[0].startswith('## ')
        m = re.search(r'\[([ABC])→', ls[0][:80])
        other = bool(m) and m.group(1) != line
        if head: skip = other
        if other: print(f'{ls[0][:120]}… [чужая линия: PLAN.md:{n}, строк {len(ls)}]')
        elif not skip or m: print('\n'.join(ls))
        n += len(ls)

def main():
    if len(sys.argv) > 2 and sys.argv[1] == '--view':
        return view(Path(sys.argv[3] if len(sys.argv) > 3 else '.llm/chain'), sys.argv[2].upper())
    d = Path(sys.argv[1] if len(sys.argv) > 1 else '.llm/chain')
    stamp = datetime.date.today().strftime('%d.%m')
    p = d / 'PLAN.md'; moved = []; keep = []
    for isit, ls in blocks(p.read_text().split('\n')):
        if isit and MARK.search(ls[0][:200]): moved += ls
        else: keep += ls
    if moved:
        p.write_text('\n'.join(keep)); put_archive(d/'history/plan_archive.md', f'Авто-ротация {stamp} (выполненные пункты PLAN.md)', moved)
    sz = len(p.read_text().encode())
    print(f'PLAN: перенесено {len(moved)} строк, размер {sz} Б' + (f' — БОЛЬШЕ {PLAN_MAX}, сожми вручную' if sz > PLAN_MAX else ''))
    s = d / 'STATUS.md'; n = 0; keep = []; moved = []
    for l in s.read_text().split('\n'):
        if l.startswith('- **'):
            n += 1
            (keep if n <= STATUS_KEEP else moved).append(l)
        else: keep.append(l)
    if moved:
        s.write_text('\n'.join(keep)); put_archive(d/'history/status_archive.md', f'Авто-ротация {stamp} (STATUS.md сверх {STATUS_KEEP})', moved)
    print(f'STATUS: перенесено {len(moved)} пунктов, размер {len(s.read_text().encode())} Б')
main()
