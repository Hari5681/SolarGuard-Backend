"""E15 — Safe CSV export and minimal dependency-free PDF 1.4 report generator."""
import csv
import datetime as dt
import io
from backend.security import csv_safe


def build_csv(events):
    """Export event rows to UTF-8 BOM CSV with formula-injection neutralization."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['received_at', 'node_id', 'message_type', 'panel_id', 'data_origin', 'payload_json'])
    for e in reversed(events):
        writer.writerow([
            csv_safe(e.get('received_at')),
            csv_safe(e.get('node_id')),
            csv_safe(e.get('message_type')),
            csv_safe(e.get('panel_id')),
            csv_safe(e.get('origin')),
            csv_safe(e.get('payload')),
        ])
    return buf.getvalue().encode('utf-8-sig')


def _pdf_escape(text):
    return str(text).encode('ascii', 'replace').decode('ascii').replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')


def build_summary_pdf(overview, origin_filter='all'):
    """Generate a valid single-page PDF 1.4 summary report using pure Python stdlib."""
    now_str = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    lines = [
        'SolarGuard AI - Backend System Summary Report',
        f'Generated (UTC): {now_str}',
        f'Origin filter: {origin_filter} | Simulation present: {overview.get("simulation_present")}',
        'Hardware actuation: DISABLED (local prototype only)',
        '-' * 72,
        'Panels:',
    ]
    for pid, data in (overview.get('panels') or {}).items():
        if not data:
            lines.append(f'  {pid}: NO DATA')
        else:
            lines.append(
                f'  {pid}: V={data.get("voltage_v")}V I={data.get("current_a")}A '
                f'P={data.get("power_w")}W Exp={data.get("expected_power_w")}W '
                f'Origin={data.get("data_origin")} Qual={data.get("quality")}'
            )
    alarm = overview.get('alarm') or {}
    lines.append('-' * 72)
    lines.append(
        f'Alarms (device): critical={alarm.get("critical")} '
        f'warning_escalation={alarm.get("warning_escalation")}'
    )
    lines.append(f'Active faults listed: {len(overview.get("faults") or [])}')
    lines.append(f'Maintenance tickets: {len(overview.get("maintenance") or [])}')
    sim_jobs = (overview.get('simulation') or {}).get('jobs') or []
    lines.append(f'Simulated cleaning jobs: {len(sim_jobs)}')
    for job in sim_jobs[:6]:
        lines.append(f'  {job.get("job_id")[:12]} {job.get("panel_id")} state={job.get("state")} reason={job.get("reason")}')
    lines.append('-' * 72)
    lines.append('Notice: Simulated records are NOT physical measurements.')

    content_cmds = ['BT', '/F1 10 Tf', '40 760 Td', '14 TL']
    for i, line in enumerate(lines[:48]):
        prefix = '' if i == 0 else 'T* '
        content_cmds.append(f'{prefix}({_pdf_escape(line)}) Tj')
    content_cmds.append('ET')
    stream = '\n'.join(content_cmds).encode('ascii')

    objs = [
        b'1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n',
        b'2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n',
        b'3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n',
        f'4 0 obj << /Length {len(stream)} >> stream\n'.encode('ascii') + stream + b'\nendstream endobj\n',
        b'5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Courier >> endobj\n',
    ]

    out = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f'xref\n0 {len(objs) + 1}\n'.encode('ascii'))
    out.extend(b'0000000000 65535 f \n')
    for off in offsets[1:]:
        out.extend(f'{off:010d} 00000 n \n'.encode('ascii'))
    out.extend(
        f'trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('ascii')
    )
    return bytes(out)
