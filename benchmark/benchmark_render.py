"""Render CSV, Markdown and SVG from a benchmark results JSON file."""
import argparse
import csv
import json
from math import floor, log10
from pathlib import Path
from xml.sax.saxutils import escape

PALETTE = ('#2563eb', '#dc2626', '#047857')
DASH_PATTERNS = {PALETTE[1]: ' stroke-dasharray="6 4"', PALETTE[2]: ' stroke-dasharray="2 3"'}


def _svg_text(x, y, value, style='', extra=''):
    return f'<text x="{x}" y="{y}" class="{style}"{extra}>{escape(str(value))}</text>'


def _chart_panel(x, y, width, heading, series, ticks, x_label, y_label, reference):
    left, right, top, bottom = 82, width - 22, 75, 206
    highest = max((value for _, _, values in series for value in values.values()), default=0)
    step = highest / 4 or .25
    magnitude = 10 ** floor(log10(step))
    step = next(unit * magnitude for unit in (1, 2, 2.5, 5, 10)
                if unit >= step / magnitude)

    def position(i):
        return (left + right) / 2 if len(ticks) == 1 else left + 12 + (
            right - left - 24) * i / (len(ticks) - 1)

    parts = [f'<g transform="translate({x} {y})">',
             f'<rect width="{width}" height="264" rx="8" fill="#fff" stroke="#cbd5e1"/>',
             _svg_text(18, 26, heading, 'panel-title')]
    for index in range(5):
        grid_y = bottom - (bottom - top) * index / 4
        value = step * index
        label = f'{value:,.6f}'.rstrip('0').rstrip('.') if value >= 1 else f'{value:.4g}'
        parts += [f'<line x1="{left}" x2="{right}" y1="{grid_y}" y2="{grid_y}" class="grid"/>',
                  _svg_text(left - 8, grid_y + 4, label, 'tick', ' text-anchor="end"')]
    for index, tick in enumerate(ticks):
        tick_x = position(index)
        if tick == reference:
            parts.append(f'<line x1="{tick_x:.2f}" x2="{tick_x:.2f}" y1="{top}" y2="{bottom}" '
                         'class="reference"/>')
        parts.append(_svg_text(tick_x, bottom + 19, tick, 'tick', ' text-anchor="middle"'))
    parts += [f'<path d="M {left} {top} V {bottom} H {right}" class="axis"/>',
              _svg_text((left + right) / 2, bottom + 40, x_label, 'axis-label', ' text-anchor="middle"'),
              _svg_text(19, (top + bottom) / 2, y_label, 'axis-label',
                        f' text-anchor="middle" transform="rotate(-90 19 {(top + bottom) / 2})"')]

    legend_x = 20
    for label, color, values in series:
        if not values:
            continue
        dash = DASH_PATTERNS.get(color, '')
        radius = 5 if color == PALETTE[0] else 3
        parts += [f'<line x1="{legend_x}" x2="{legend_x + 20}" y1="49" y2="49" '
                  f'stroke="{color}" stroke-width="2"{dash}/>',
                  f'<circle cx="{legend_x + 10}" cy="49" r="{radius}" fill="{color}"/>',
                  _svg_text(legend_x + 25, 53, label, 'legend')]
        legend_x += 42 + len(label) * 7

        points = {}
        for index, tick in enumerate(ticks):
            if tick in values:
                point_y = bottom - (bottom - top) * values[tick] / (step * 4)
                points[index] = (position(index), point_y)
        for index, (point_x, point_y) in points.items():
            if index + 1 in points:
                next_x, next_y = points[index + 1]
                parts.append(f'<line x1="{point_x:.2f}" y1="{point_y:.2f}" x2="{next_x:.2f}" y2="{next_y:.2f}" '
                             f'stroke="{color}" stroke-width="2"{dash}/>')
        for index, (point_x, point_y) in points.items():
            tooltip = escape(f'{label} · {ticks[index]} · {y_label} · {values[ticks[index]]:.5g}')
            parts.append(f'<circle cx="{point_x:.2f}" cy="{point_y:.2f}" r="{radius}" fill="{color}">'
                         f'<title>{tooltip}</title></circle>')
    if not any(values for _, _, values in series):
        parts.append(_svg_text((left + right) / 2, (top + bottom) / 2, 'Chưa có mẫu',
                               'tick', ' text-anchor="middle"'))
    parts.append('</g>')
    return parts


def _write_chart(path, title, description, panels, ticks, x_label, y_label, reference=None):
    panel_width, panel_height, gap = 576, 264, 18
    columns = 2 if len(panels) > 1 else 1
    width = columns * panel_width + (columns + 1) * gap
    height = 96 + ((len(panels) + columns - 1) // columns) * (panel_height + gap)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="title description">',
             f'<title id="title">{escape(title)}</title>',
             f'<desc id="description">{escape(description)}</desc>',
             '<style>text{font-family:DejaVu Sans,sans-serif;fill:#0f172a}'
             '.title{font-size:23px;font-weight:700}.panel-title{font-size:15px;font-weight:700}'
             '.subtitle,.axis-label{font-size:12px}.legend,.tick{font-size:11px}'
             '.grid{stroke:#e2e8f0}.reference{stroke:#a16207;stroke-dasharray:4 4}'
             '.axis{stroke:#64748b;fill:none}</style>',
             f'<rect width="{width}" height="{height}" fill="#f8fafc"/>',
             _svg_text(gap, 36, title, 'title'), _svg_text(gap, 60, description, 'subtitle')]
    for index, (heading, series) in enumerate(panels):
        row, column = divmod(index, columns)
        parts.extend(_chart_panel(gap + column * (panel_width + gap), 78 + row * (panel_height + gap),
                                  panel_width, heading, series, ticks, x_label, y_label, reference))
    parts.append('</svg>')
    path.write_text('\n'.join(parts), encoding='utf-8')


def _index_chart(out, values):
    scales = sorted({scale for scale, _ in values})
    ticks = {scale: f'{scale // 1000}k' for scale in scales}
    panels = []
    for name in sorted({name for _, name in values}):
        for source, field in (('Server (explain)', 'server'), ('Ứng dụng (truy vấn thật)', 'client')):
            series = []
            for phase, label, color in (('before', 'Trước Index', PALETTE[0]),
                                        ('after', 'Sau Index', PALETTE[1])):
                points = {}
                for scale in scales:
                    value = values.get((scale, name), {}).get(phase, {}).get(field)
                    if value is not None:
                        points[ticks[scale]] = value
                series.append((label, color, points))
            panels.append((f'{name} · {source}', series))
    if panels:
        _write_chart(out / 'benchmark_chart.svg', 'Thời gian truy vấn trước và sau khi tạo index',
                     'Trung vị server từ explain và trung vị ứng dụng từ lần chạy thật. '
                     'Mỗi ô có thang độ trễ riêng.', panels, list(ticks.values()),
                     'Số document', 'Thời gian (ms)')


def server_value(explain):
    return explain.get('serverMedianMs', explain.get('executionTimeMillisEstimate')
                            if explain.get('executionTimeMillis') is None
                            else explain.get('executionTimeMillis'))


def render(results_path):
    results_path = Path(results_path)
    rows = json.loads(results_path.read_text(encoding='utf-8'))
    transactions = []
    if isinstance(rows, dict):
        render_load(results_path.parent, rows)
        transactions = [
            (item['scale'], group['workers'], group['workload'], group['metrics'][group['workload']])
            for item in rows['scales'] for group in item.get('writes', [])
            if group['workload'] in ('create_comment_separate', 'create_comment_shared')
        ]
        transactions.sort(key=lambda row: row[:3])
        rows = [row for row in rows['scales'] if 'before' in row or 'after' in row]
        if not rows and not transactions:
            return
    render_index(results_path.parent, rows, transactions)


def render_index(out, rows, transactions=()):
    if not rows and not transactions:
        raise ValueError('Không có kết quả benchmark')
    with (out / 'benchmark_table.csv').open('w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(['scale', 'query', 'phase', 'server_median_ms', 'server_metric',
                         'client_median_ms', 'client_mean_ms', 'docs_examined',
                         'keys_examined', 'sort', 'workers', 'client_p95_ms',
                         'success_per_second', 'attempted', 'errors', 'timeouts', 'error_rate'])
        for item in rows:
            for phase in ('before', 'after'):
                for name, query in item.get(phase, {}).get('queries', {}).items():
                    explain = query.get('explain', {})
                    writer.writerow([item['scale'], name, phase, server_value(explain),
                        'executionTimeMillisEstimate' if name == 'Q4_teacher_report'
                        else 'executionTimeMillis',
                        round(query['timing']['medianMs'], 3),
                        round(query['timing']['meanMs'], 3),
                        explain.get('totalDocsExamined'),
                        explain.get('totalKeysExamined'), explain.get('hasSort')])
        for scale, workers, operation, metrics in transactions:
            writer.writerow([scale, operation, 'after', None, None, metrics['p50Ms'],
                             None, None, None, None, workers, metrics['p95Ms'],
                             metrics['successPerSecond'], metrics['attempted'],
                             metrics['attempted'] - metrics['successes'], metrics['timeouts'],
                             metrics['errorRate']])
    lines = ['# Kết quả benchmark', '',
             'Server: trung vị các lần `explain`, không gồm truyền dữ liệu qua mạng. '
             'Q4 dùng ước lượng của stage cuối aggregation (≈). '
             'Ứng dụng: trung vị các lần chạy thật đo bằng `perf_counter`.', '',
             '| Tổng document | Truy vấn | Server trước → sau (ms) | '
             'Ứng dụng trước → sau (ms) | Docs trước → sau | SORT trước → sau |',
             '|---:|---|---:|---:|---:|---|']
    chart_values = {}
    for item in rows:
        before = item.get('before', {}).get('queries', {})
        after = item.get('after', {}).get('queries', {})
        for name in sorted(set(before) | set(after)):
            a, b = before.get(name), after.get(name)
            def show(query, key):
                if query is None:
                    return '—'
                value = query.get('explain', {}).get(key)
                return '—' if value is None else str(value)
            def server(query):
                if query is None:
                    return '—'
                value = server_value(query.get('explain', {}))
                return '—' if value is None else ('≈' if name == 'Q4_teacher_report' else '') + f'{value:g}'
            def client(query):
                return '—' if query is None else f'{query["timing"]["medianMs"]:.2f}'
            lines.append(f'| {item["scale"]:,} | {name} | {server(a)} → {server(b)} | '
                         f'{client(a)} → {client(b)} | '
                         f'{show(a, "totalDocsExamined")} → {show(b, "totalDocsExamined")} | '
                         f'{show(a, "hasSort")} → {show(b, "hasSort")} |')
            chart_values[item['scale'], name] = {
                phase: {'server': server_value(query['explain']), 'client': query['timing']['medianMs']}
                for phase, query in (('before', a), ('after', b)) if query is not None}
    lines += ['', '[Biểu đồ thời gian server và ứng dụng](benchmark_chart.svg).', '',
              'Xem [results.json](results.json) để biết từng lần đo, key/document đã quét '
              'và winning plan. Một lượt chỉ có phase `after` được giữ riêng trong `runs/`.', '']
    if not rows:
        lines = ['# Kết quả benchmark', '']
    if transactions:
        lines += ['## Thêm phản hồi bằng transaction sau khi tạo index', '',
                  '`create_comment_separate` dùng một bài riêng cho mỗi luồng. '
                  '`create_comment_shared` cho các luồng ghi vào cùng một bài. '
                  'p50 và p95 tính trên các thao tác thành công.', '',
                  '| Document | Luồng | Thao tác | Thành công/s | p50 (ms) | p95 (ms) | Số lần thử | Lỗi | Timeout | Tỷ lệ lỗi |',
                  '|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|']
        for scale, workers, operation, metrics in transactions:
            lines.append(
                f'| {scale:,} | {workers} | {operation} | {metrics["successPerSecond"]:.2f} | '
                f'{_number(metrics["p50Ms"])} | {_number(metrics["p95Ms"])} | {metrics["attempted"]} | '
                f'{metrics["attempted"] - metrics["successes"]} | {metrics["timeouts"]} | '
                f'{metrics["errorRate"]:.2%} |')
        lines += ['', '[Chi tiết các phép đo tải](benchmark_load.md).', '']
    (out / 'benchmark_summary.md').write_text('\n'.join(lines), encoding='utf-8')
    _index_chart(out, chart_values)


def _number(value, digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def _cell(value):
    if value is None:
        return '—'
    return str(value).replace('|', '&#124;').replace('\n', ' ').replace('\r', ' ')


def _outcome(value):
    return {'passed': 'Đạt', 'failed': 'Không đạt', 'insufficient': 'Chưa đủ bằng chứng',
            None: 'Chưa chạy'}[value]


def _error_counts(errors):
    return ', '.join(f'{name} × {count}' for name, count in sorted(errors.items()))


def _verification_lines(verification):
    replica = verification['replicaSet']
    lines = [
        '## Kiểm chứng bắt buộc', '',
        '| Kiểm chứng | Kết quả | Dữ liệu trước | Dữ liệu sau hoặc bằng chứng | Lỗi |',
        '|---|---|---|---|---|',
        f'| Replica set | {_outcome(replica["outcome"])} | — | '
        f'{_cell(replica["setName"])} · {_cell(replica["method"])} · {_cell(replica["observedAt"])} | '
        f'{_cell(replica["limitations"] or None)} |',
    ]
    for case in verification['transactions']:
        error = case.get('error')
        if case.get('fixtureError'):
            error = {'transaction': error, 'fixture': case['fixtureError']}
        lines.append(f'| {case["case"]} ({verification["transactionScale"]:,}) | '
                     f'{_outcome(case["outcome"])} | {_cell(case.get("before"))} | '
                     f'{_cell(case.get("after"))} | {_cell(error)} |')
    if not verification['transactions']:
        lines += ['| commit | Chưa chạy | — | — | — |', '| rollback | Chưa chạy | — | — | — |']
    lines += ['', f'Host được báo cáo — {_cell(", ".join(replica["expectedHosts"]))}', '',
              '| Thành viên quan sát được | Vai trò | Health | Replica set | Thời điểm |',
              '|---|---|---:|---|---|']
    for row in replica['members']:
        values = (row['host'], row['role'], row['health'], row['setName'], row['observedAt'])
        lines.append('| ' + ' | '.join(map(_cell, values)) + ' |')
    lines += ['', 'Kiểm chứng replica set phản ánh thời điểm quan sát. '
                  'Thời gian phục hồi sau failover thuộc một phép đo riêng.', '']
    return lines


def _load_charts(out, metrics, pool_size):
    workers = sorted({workers for _, _, workers in metrics})
    ticks = [str(count) for count in workers]
    scales = sorted({scale for scale, _, _ in metrics})
    operations = sorted({operation for _, operation, _ in metrics})
    separate = 'create_comment_separate'
    shared = 'create_comment_shared'
    settings = (
        ('successPerSecond', 'benchmark_throughput.svg', 'Thông lượng theo số luồng',
         'Thông lượng (ops/s)'),
        ('p95Ms', 'benchmark_p95.svg', 'Độ trễ p95 theo số luồng', 'Độ trễ p95 (ms)'),
    )
    description = f'maxPoolSize={pool_size} trên mỗi máy chủ. Mỗi ô có thang đo riêng.'
    if str(pool_size) in ticks:
        description += ' Đường dọc đánh dấu số luồng bằng giới hạn pool.'
    for field, filename, title, y_label in settings:
        def points(scale, operation):
            values = {}
            for count in workers:
                value = metrics.get((scale, operation, count), {}).get(field)
                if value is not None:
                    values[str(count)] = value
            return values

        panels = [(operation, [(f'{scale:,} doc', color, points(scale, operation))
                               for scale, color in zip(scales, PALETTE)])
                  for operation in operations]
        if field == 'p95Ms':
            for scale in scales:
                if not all(any((scale, operation, count) in metrics for count in workers)
                           for operation in (separate, shared)):
                    continue
                panels.append((f'Phản hồi bài riêng và bài chung · {scale:,} doc', [
                    ('Bài riêng', PALETTE[0], points(scale, separate)),
                    ('Bài chung', PALETTE[1], points(scale, shared)),
                ]))
        _write_chart(out / filename, title, description, panels, ticks, 'Số luồng', y_label,
                     reference=str(pool_size))


def render_load(out, report):
    env = report['environment']
    lines = ['# Benchmark tải Python/PyMongo → MongoDB', '',
             f'Máy đo **{_cell(env["host"])}**, vị trí **{_cell(env["location"])}**. '
             f'Database **{_cell(env["database"])}**, cấu hình cluster **{_cell(env["cluster"])}**.',
             f'Chế độ **{_cell(env["mode"])}**, bắt đầu **{_cell(env["observedAt"])}**. '
             f'`maxPoolSize={env["maxPoolSize"]}` trên mỗi server, '
             f'timeout thao tác **{env["timeoutSeconds"]:g} s**, '
             f'timeout chọn server **{env["serverSelectionTimeoutSeconds"]:g} s**.', '']
    if 'pymongoVersion' in env:
        lines += [
            f'Python **{env["pythonVersion"]}**, PyMongo **{env["pymongoVersion"]}**, '
            f'`retryWrites={env["retryWrites"]}`, `readPreference={env["readPreference"]}`, '
            f'`writeConcern={env["writeConcern"] or "mặc định"}`.', '',
        ]
    lines += [f'Mỗi mức chạy {env["loadRepeats"]} lượt, mỗi lượt {env["operations"]} thao tác '
              'cho mỗi loại. Tập Q1–Q3 có tỷ lệ 1:1:1. Thông lượng lấy tổng số thành công chia '
              'tổng thời gian đo. p50 là trung vị, p95 dùng hạng gần nhất của các mẫu thành công. '
              'Làm nóng, chuẩn bị và dọn dữ liệu được thực hiện ngoài thời gian đo.', '',
              *_verification_lines(report['verification'])]

    metrics = {}
    workloads = {}
    for item in sorted(report['scales'], key=lambda row: row['scale']):
        for scenario in ('concurrency', 'writes'):
            for workload in item.get(scenario, []):
                for operation, values in workload['metrics'].items():
                    key = (item['scale'], operation, workload['workers'])
                    metrics[key] = values
                    workloads[key] = workload

    first_scales = {}
    for scale, operation, workers in metrics:
        first_scales.setdefault((operation, workers), scale)
    header = ('| Document | Luồng | Thao tác | Thành công/s | p50 (ms) | p95 (ms) | Lỗi | '
              'Timeout | Tỷ lệ lỗi | Loại lỗi | So với 1 luồng | So với mốc nhỏ nhất | Kiểm tra ghi |')
    separator = '|---:|---:|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---|'
    tables = {False: [], True: []}
    saturation = []
    with (out / 'benchmark_load.csv').open('w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle, lineterminator='\n')
        writer.writerow(['scale', 'workers', 'operation', 'attempted', 'successes',
                         'success_per_second', 'p50_ms', 'p95_ms', 'errors', 'timeouts',
                         'error_rate', 'error_types', 'warmup_errors', 'throughput_vs_one_worker',
                         'base_scale', 'throughput_vs_base_scale', 'p95_delta_vs_base_ms',
                         'write_consistency'])
        for (scale, operation, workers), values in metrics.items():
            workload = workloads[scale, operation, workers]
            speed = values['successPerSecond']
            p95 = values['p95Ms']
            error_count = values['attempted'] - values['successes']
            error_types = _error_counts(values['errors'])
            warmup = [run.get('warmupErrors', {}) for run in workload['runs']]
            base_scale = first_scales[operation, workers]
            base = metrics[base_scale, operation, workers]
            one_worker_rate = metrics.get((scale, operation, 1), {}).get('successPerSecond')
            base_rate = base['successPerSecond']
            relative_workers = speed / one_worker_rate if one_worker_rate else None
            relative_scale = speed / base_rate if base_rate else None
            delta_p95 = p95 - base['p95Ms'] if p95 is not None and base['p95Ms'] is not None else None
            checked = [run['consistency']['passed'] for run in workload['runs'] if 'consistency' in run]
            consistency = (f'{sum(checked)}/{len(checked)} lượt đạt' if checked else '—')
            writer.writerow([scale, workers, operation, values['attempted'], values['successes'],
                             speed, values['p50Ms'], p95, error_count, values['timeouts'],
                             values['errorRate'], error_types, json.dumps(warmup) if any(warmup) else '',
                             relative_workers, base_scale, relative_scale, delta_p95, consistency])
            comparison = (f'{_number(relative_scale)}× tại {base_scale:,}; '
                          f'Δ p95 {_number(delta_p95)} ms' if relative_scale is not None else '—')
            tables[operation == 'Q4_teacher_report'].append(
                f'| {scale:,} | {workers} | {operation} | {speed:.2f} | {_number(values["p50Ms"])} | '
                f'{_number(p95)} | {error_count} | {values["timeouts"]} | {values["errorRate"]:.2%} | '
                f'{_cell(error_types or None)} | {_number(relative_workers)}× | {comparison} | {consistency} |')
            if workers == 20 and operation == workload['workload'] and (scale, operation, 10) in metrics:
                ten = metrics[scale, operation, 10]
                ten_rate = ten['successPerSecond']
                if (ten_rate and abs(speed / ten_rate - 1) <= .05
                        and p95 is not None and ten['p95Ms'] is not None and p95 > ten['p95Ms']):
                    saturation.append(f'- {scale:,} document, {operation} — '
                                      f'{ten_rate:.2f} → {speed:.2f} thành công/s, '
                                      f'p95 {ten["p95Ms"]:.2f} → {p95:.2f} ms.')

    if tables[False]:
        lines += ['## Đọc Q1–Q3 và ghi', '', header, separator, *tables[False], '']
    if tables[True]:
        lines += ['## Q4 Báo cáo giáo viên', '', header, separator, *tables[True], '']
    if metrics:
        _load_charts(out, metrics, env['maxPoolSize'])
        lines += ['## So sánh khả năng mở rộng', '',
                  '[Biểu đồ thông lượng](benchmark_throughput.svg) và '
                  '[biểu đồ p95](benchmark_p95.svg) theo số luồng.', '',
                  'Cột so với 1 luồng giữ nguyên quy mô. Cột so với mốc nhỏ nhất giữ nguyên số luồng '
                  'và ghi thay đổi p95. Ở 20 luồng, thời gian chờ kết nối khi pool có giới hạn '
                  f'{env["maxPoolSize"]} có thể góp phần làm tăng p95.', '',
                  'Dấu hiệu bão hòa được ghi khi thông lượng thay đổi trong khoảng ±5% từ '
                  '10 lên 20 luồng và p95 tăng.', '',
                  *(saturation or ['Các lượt đã đo chưa ghi nhận dấu hiệu theo tiêu chí này.']), '']
    invalid = [item['scale'] for item in report['scales'] if item.get('seedValidatedAfterLoad') is False]
    if invalid:
        lines += ['Kiểm tra lại dữ liệu seed sau tải thất bại ở mốc '
                  + ', '.join(f'{scale:,}' for scale in invalid) + '.', '']
    lines += ['[JSON kết quả](results.json) lưu mẫu từng lượt, lỗi làm nóng và chi tiết kiểm tra từng bài.', '']
    (out / 'benchmark_load.md').write_text('\n'.join(lines), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--results', default='benchmark_results/results.json')
    render(parser.parse_args().results)
