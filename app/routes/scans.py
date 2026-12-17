from flask import Blueprint, render_template, redirect, url_for, flash, request, send_file, abort, jsonify, Response
from flask_login import login_required, current_user
from app import db
from app.models import Scan, ScanResult, ScanShare, User, AuditLog, AISummary, CloudScan, ZapScanProgress
from app.forms import ShareWithUserForm, GeneratePublicLinkForm, TransferOwnershipForm
from app.utils import format_duration
from pathlib import Path
from datetime import datetime, timedelta
import csv
import io
import os
import shutil

bp = Blueprint('scans', __name__, url_prefix='/scans')

# Public share links are disabled for 2.0: the feature mints a token but
# nothing consumes it, so it produced a success message and a dead link.
# See docs/development/V2.0_RELEASE_DEFECTS.md. Turning this back on requires
# a route that serves a scan by token (expiry and revocation enforced) and UI
# that actually surfaces the URL.
PUBLIC_SHARE_LINKS_ENABLED = False


def check_scan_access(scan, required_permission='view'):
    """
    Check if current user can access this scan
    
    Args:
        scan: Scan object
        required_permission: 'view' or 'edit'
    
    Returns:
        tuple: (has_access: bool, permission_level: str or None)
    """
    # Admin always has full access
    if current_user.is_authenticated and current_user.is_admin:
        return (True, 'edit')
    
    # Owner always has full access
    if current_user.is_authenticated and scan.user_id == current_user.id:
        return (True, 'edit')
    
    # Check if shared with current user
    if current_user.is_authenticated:
        share = ScanShare.query.filter_by(
            scan_id=scan.id,
            shared_with_user_id=current_user.id
        ).first()
        
        if share and not share.is_expired():
            # Check if user has required permission level
            if required_permission == 'view':
                return (True, share.permission_level)
            elif required_permission == 'edit' and share.permission_level == 'edit':
                return (True, 'edit')
            else:
                return (False, None)
    
    return (False, None)


def check_scan_access_simple(scan):
    """Simple access check for backward compatibility (returns bool)"""
    has_access, _ = check_scan_access(scan, 'view')
    return has_access


@bp.route('/')
@login_required
def list():
    """List scans with pagination (filtered by user unless admin)"""
    page = request.args.get('page', 1, type=int)
    per_page = 20
    
    # Get filter parameters
    status_filter = request.args.get('status', '')
    target_filter = request.args.get('target', '')
    tag_filter = request.args.get('tag', '').strip()
    batch_id_filter = request.args.get('batch_id', '').strip()

    # Build query - filter by user unless admin
    if current_user.is_admin:
        query = Scan.query
    else:
        query = Scan.query.filter_by(user_id=current_user.id)

    if status_filter:
        query = query.filter(Scan.status == status_filter)

    if target_filter:
        query = query.filter(Scan.target.contains(target_filter))

    if tag_filter:
        query = query.filter(Scan.tags.contains(tag_filter))

    if batch_id_filter:
        query = query.filter(Scan.batch_id == batch_id_filter)

    # Order by most recent first
    query = query.order_by(Scan.started_at.desc())

    # Paginate
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    scans = pagination.items

    batch_summary = None
    if batch_id_filter:
        if current_user.is_admin:
            batch_q = Scan.query.filter_by(batch_id=batch_id_filter)
        else:
            batch_q = Scan.query.filter_by(batch_id=batch_id_filter, user_id=current_user.id)
        batch_scans_all = batch_q.all()
        counts = {'total': len(batch_scans_all), 'pending': 0, 'running': 0,
                  'completed': 0, 'failed': 0}
        for s in batch_scans_all:
            counts[s.status] = counts.get(s.status, 0) + 1
        batch_summary = {
            'batch_id': batch_id_filter,
            'batch_id_short': batch_id_filter[:8],
            'counts': counts,
        }

    from app.models import AISettings
    ai_enabled = False
    try:
        ai_enabled = AISettings.get().ai_enabled
    except Exception:
        pass

    return render_template(
        'scan_history.html',
        scans=scans,
        pagination=pagination,
        status_filter=status_filter,
        target_filter=target_filter,
        tag_filter=tag_filter,
        batch_id_filter=batch_id_filter,
        batch_summary=batch_summary,
        format_duration=format_duration,
        ai_enabled=ai_enabled,
    )

@bp.route('/<int:scan_id>')
@login_required
def detail(scan_id):
    """View scan details"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Check access permission
    if not check_scan_access_simple(scan):
        flash('You do not have permission to view this scan', 'danger')
        return redirect(url_for('scans.list'))
    
    # Get scan results from database
    db_results = {result.plugin_name: result for result in scan.results.all()}
    
    # Build plugin status list based on file existence
    plugin_statuses = []
    output_dir = Path(scan.output_dir) if scan.output_dir else None
    
    # Determine which plugins to check
    if scan.plugins:
        # Specific plugins were selected
        plugin_list = scan.plugin_list
    elif output_dir and output_dir.exists():
        # No specific plugins - scan processed files in output directory
        # Only use _processed.json files as they are the source of truth
        from app.utils import extract_plugin_name_from_file
        plugin_set = set()
        for json_file in output_dir.glob("*_processed.json"):
            # Skip non-plugin files
            if json_file.name == 'kast_report.json':
                continue
            # Extract plugin name consistently
            plugin_name = extract_plugin_name_from_file(json_file)
            plugin_set.add(plugin_name)
        plugin_list = sorted(plugin_set)
    else:
        # No plugins specified and no output directory yet
        plugin_list = []
    
    # Get plugin types to filter based on scan mode
    from app.utils import get_available_plugins, read_kast_info_plugin_statuses
    all_plugins = get_available_plugins()
    plugin_types = {name: ptype for name, _, ptype in all_plugins}

    # Terminal statuses kast reported for plugins that produced no output files
    # (e.g. "unavailable" when the plugin's tool is missing). Used only as a
    # fallback below, so file presence stays the source of truth.
    kast_info_statuses = read_kast_info_plugin_statuses(output_dir)

    # Check status for each plugin
    for plugin in plugin_list:
        # Filter based on scan mode
        plugin_type = plugin_types.get(plugin, 'passive')  # Default to passive if unknown
        
        # Skip active plugins if this is a passive scan
        if scan.scan_mode == 'passive' and plugin_type == 'active':
            continue
        
        plugin_data = {
            'plugin_name': plugin,
            'status': 'pending',
            'findings_count': 0,
            'executed_at': None,
            'started_at': None,
            'duration_seconds': None
        }

        # Check file existence to determine status
        if output_dir and output_dir.exists():
            processed_file = output_dir / f"{plugin}_processed.json"
            raw_file = output_dir / f"{plugin}.json"

            if processed_file.exists():
                # Plugin completed
                plugin_data['status'] = 'completed'
                # Get data from database if available
                if plugin in db_results:
                    plugin_data['findings_count'] = db_results[plugin].findings_count
                    plugin_data['executed_at'] = db_results[plugin].executed_at
                    plugin_data['started_at'] = db_results[plugin].started_at
                    plugin_data['duration_seconds'] = db_results[plugin].duration_seconds
            elif raw_file.exists():
                # Plugin in progress
                plugin_data['status'] = 'in_progress'
                if plugin in db_results:
                    plugin_data['started_at'] = db_results[plugin].started_at
            elif plugin in kast_info_statuses:
                # No output files, but kast finished and recorded why this
                # plugin produced nothing (unavailable / failed / skipped).
                plugin_data['status'] = kast_info_statuses[plugin]
            # else: status remains 'pending'

        plugin_statuses.append(plugin_data)
    
    # Check if HTML report exists, and whether it has an embedded AI summary section.
    # Read only the first 8 KB — the AI section is always near the top of the kast template.
    report_path = None
    report_has_ai_summary = False
    if scan.output_dir:
        potential_report = Path(scan.output_dir) / 'kast_report.html'
        if potential_report.exists():
            report_path = str(potential_report)
            try:
                with open(potential_report, 'r', errors='replace') as _rf:
                    report_has_ai_summary = 'class="ai-summary"' in _rf.read(8192)
            except OSError:
                pass
    
    # Check if email functionality is enabled
    from app.models import SystemSettings, AISettings
    email_enabled = SystemSettings.get_setting('email_enabled', False)

    ai_enabled = False
    try:
        ai_enabled = AISettings.get().ai_enabled
    except Exception:
        pass

    # Generate CLI command for display
    from flask import current_app
    # Use actual command if available (includes all --set args), otherwise generate it
    if scan.actual_cli_command:
        cli_command = scan.actual_cli_command
    else:
        cli_command = scan.get_cli_command(current_app.config['KAST_CLI_PATH'])

    return render_template(
        'scan_detail.html',
        scan=scan,
        results=plugin_statuses,
        report_path=report_path,
        report_has_ai_summary=report_has_ai_summary,
        format_duration=format_duration,
        email_enabled=email_enabled,
        cli_command=cli_command,
        ai_enabled=ai_enabled,
    )

@bp.route('/<int:scan_id>/delete', methods=['POST'])
@login_required
def delete(scan_id):
    """Delete a scan (owner or admin only)"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Check permission to delete (need edit permission)
    has_access, permission = check_scan_access(scan, 'edit')
    if not has_access:
        flash('You do not have permission to delete this scan', 'danger')
        return redirect(url_for('scans.list'))
    
    target = scan.target
    output_dir = scan.output_dir

    # Delete related rows not covered by Scan.results cascade before removing the scan.
    # These models define the FK on their own side with no cascade, so SQLAlchemy would
    # try to NULL out scan_id (which is NOT NULL) causing an IntegrityError.
    AISummary.query.filter_by(scan_id=scan_id).delete()
    ScanShare.query.filter_by(scan_id=scan_id).delete()
    ZapScanProgress.query.filter_by(scan_id=scan_id).delete()
    cloud = CloudScan.query.filter_by(scan_id=scan_id).first()
    if cloud:
        from app.models import CloudOrphan
        CloudOrphan.query.filter_by(cloud_scan_id=cloud.id).delete()
        db.session.delete(cloud)

    db.session.delete(scan)
    db.session.commit()
    
    # Delete output directory from disk if it exists
    if output_dir:
        output_path = Path(output_dir)
        if output_path.exists() and output_path.is_dir():
            try:
                shutil.rmtree(output_path)
                flash(f'Scan for {target} and its output directory deleted successfully', 'success')
            except Exception as e:
                flash(f'Scan for {target} deleted from database, but failed to delete output directory: {str(e)}', 'warning')
        else:
            flash(f'Scan for {target} deleted successfully', 'success')
    else:
        flash(f'Scan for {target} deleted successfully', 'success')
    
    return redirect(url_for('scans.list'))

@bp.route('/<int:scan_id>/report')
@login_required
def view_report(scan_id):
    """View HTML report (renders wrapper page; report content served via report_html_raw)."""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))

    if not check_scan_access_simple(scan):
        flash('You do not have permission to view this report', 'danger')
        return redirect(url_for('scans.list'))

    if not scan.output_dir:
        flash('No output directory found for this scan', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))

    report_path = Path(scan.output_dir) / 'kast_report.html'
    if not report_path.exists():
        flash('Report file not found', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))

    return render_template('report_viewer.html', scan=scan)


@bp.route('/<int:scan_id>/report-html')
@login_required
def report_html_raw(scan_id):
    """Serve report HTML with all local assets inlined.

    CSS is inlined as <style> blocks and images are embedded as base64 data
    URIs so the sandboxed iframe never needs to make additional authenticated
    requests.  Without this, SameSite=Lax cookies are not sent from a null-
    origin sandbox, causing @login_required to block every asset request.
    """
    import re
    import base64
    import mimetypes as _mimetypes

    scan = db.session.get(Scan, scan_id)
    if not scan:
        abort(404)
    if not check_scan_access_simple(scan):
        abort(403)
    if not scan.output_dir:
        abort(404)

    report_path = Path(scan.output_dir) / 'kast_report.html'
    if not report_path.exists():
        abort(404)

    with open(report_path, 'r', errors='replace') as f:
        report_html = f.read()

    output_dir = Path(scan.output_dir).resolve()

    def _safe_path(filename):
        """Return resolved path only if it stays inside output_dir."""
        bare = filename.lstrip('./').split('/')[-1] if '/' in filename.lstrip('./') else filename.lstrip('./')
        p = (output_dir / bare).resolve()
        if str(p).startswith(str(output_dir)) and p.is_file():
            return p
        return None

    # Inline CSS: replace <link rel="stylesheet" href="..."> with <style>...</style>
    def inline_css(match):
        href = match.group(1)
        if href.startswith(('http://', 'https://', '//', 'data:')):
            return match.group(0)
        p = _safe_path(href)
        if p:
            try:
                with open(p, 'r', errors='replace') as f:
                    content = f.read()
                return f'<style>\n{content}\n</style>'
            except OSError:
                pass
        return match.group(0)

    for css_pat in [
        r'<link\s+rel=["\']stylesheet["\']\s+href=["\']([^"\']+)["\'][^>]*/?>',
        r'<link\s+href=["\']([^"\']+)["\'][^>]*rel=["\']stylesheet["\'][^>]*/?>',
    ]:
        report_html = re.sub(css_pat, inline_css, report_html, flags=re.IGNORECASE)

    # Inline images: replace src="..." with base64 data URIs
    def inline_image(match):
        attr = match.group(1)
        src = match.group(2)
        if src.startswith(('http://', 'https://', '//', 'data:')):
            return match.group(0)
        p = _safe_path(src)
        if p:
            try:
                with open(p, 'rb') as f:
                    b64 = base64.b64encode(f.read()).decode()
                mime, _ = _mimetypes.guess_type(str(p))
                mime = mime or 'image/png'
                return f'{attr}="data:{mime};base64,{b64}"'
            except OSError:
                pass
        return match.group(0)

    report_html = re.sub(
        r'(src)=["\']([^"\']+\.(?:png|jpg|jpeg|gif|svg|webp))["\']',
        inline_image,
        report_html,
        flags=re.IGNORECASE,
    )

    return Response(
        report_html,
        content_type='text/html; charset=utf-8',
        headers={'X-Content-Type-Options': 'nosniff'},
    )

@bp.route('/<int:scan_id>/download')
@login_required
def download_report(scan_id):
    """Download report (PDF or HTML)"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        abort(404)
    
    # Check access permission
    if not check_scan_access_simple(scan):
        abort(403)
    
    if not scan.output_dir:
        abort(404)
    
    # Get format parameter (default to PDF)
    report_format = request.args.get('format', 'pdf').lower()
    
    # Determine file path and download name based on format
    if report_format == 'pdf':
        report_path = Path(scan.output_dir) / 'kast_report.pdf'
        download_name = f'kast_report_{scan.target}_{scan.id}.pdf'
    elif report_format == 'html':
        report_path = Path(scan.output_dir) / 'kast_report.html'
        download_name = f'kast_report_{scan.target}_{scan.id}.html'
    else:
        # Invalid format
        flash('Invalid report format requested', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    if not report_path.exists():
        flash(f'{report_format.upper()} report not found. Please ensure the scan has completed and generated the report.', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    return send_file(
        report_path,
        as_attachment=True,
        download_name=download_name
    )

@bp.route('/<int:scan_id>/<path:filename>')
@login_required
def serve_scan_file(scan_id, filename):
    """Serve static files from scan output directory (e.g., kast_style.css)"""
    scan = db.session.get(Scan, scan_id)
    if not scan or not scan.output_dir:
        abort(404)
    
    # Check access permission
    if not check_scan_access_simple(scan):
        abort(403)

    # Security: only allow specific file types
    allowed_extensions = {'.css', '.js', '.png', '.jpg', '.jpeg', '.gif', '.svg',
                          '.webp', '.avif'}
    file_path = Path(scan.output_dir) / filename
    
    # Check file extension
    if file_path.suffix.lower() not in allowed_extensions:
        abort(403)
    
    # Prevent directory traversal
    try:
        file_path = file_path.resolve()
        output_dir = Path(scan.output_dir).resolve()
        if not str(file_path).startswith(str(output_dir)):
            abort(403)
    except Exception:
        abort(403)
    
    if not file_path.exists() or not file_path.is_file():
        abort(404)
    
    return send_file(file_path)

@bp.route('/<int:scan_id>/files')
@bp.route('/<int:scan_id>/files/<path:subpath>')
@login_required
def list_files(scan_id, subpath=None):
    """Display directory listing of scan output files"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Check access permission
    if not check_scan_access_simple(scan):
        flash('You do not have permission to view this scan\'s files', 'danger')
        return redirect(url_for('scans.list'))
    
    if not scan.output_dir:
        flash('No output directory found for this scan', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    output_path = Path(scan.output_dir)
    
    if not output_path.exists():
        flash('Output directory does not exist', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    # Determine the current directory to display
    if subpath:
        current_path = output_path / subpath
    else:
        current_path = output_path
    
    # Security: Prevent directory traversal attacks
    try:
        current_path = current_path.resolve()
        output_path_resolved = output_path.resolve()
        
        # Ensure the requested path is within the scan's output directory
        if not str(current_path).startswith(str(output_path_resolved)):
            flash('Invalid path requested', 'danger')
            return redirect(url_for('scans.list_files', scan_id=scan_id))
    except Exception:
        flash('Error resolving path', 'danger')
        return redirect(url_for('scans.list_files', scan_id=scan_id))
    
    # Check if the path exists and is a directory
    if not current_path.exists():
        flash('Directory does not exist', 'warning')
        return redirect(url_for('scans.list_files', scan_id=scan_id))
    
    if not current_path.is_dir():
        flash('Path is not a directory', 'warning')
        return redirect(url_for('scans.list_files', scan_id=scan_id))
    
    # Build breadcrumb navigation
    breadcrumbs = []
    if subpath:
        parts = Path(subpath).parts
        breadcrumb_path = ''
        for part in parts:
            if breadcrumb_path:
                breadcrumb_path = f"{breadcrumb_path}/{part}"
            else:
                breadcrumb_path = part
            breadcrumbs.append({
                'name': part,
                'path': breadcrumb_path
            })
    
    # Collect all files and directories in current path
    files = []
    directories = []
    
    try:
        for item in sorted(current_path.iterdir()):
            item_stat = item.stat()
            
            # Calculate relative path from output directory
            try:
                rel_path = item.relative_to(output_path_resolved)
                item_path = str(rel_path)
            except ValueError:
                # Should not happen due to security check above
                continue
            
            item_info = {
                'name': item.name,
                'path': item_path,
                'size': item_stat.st_size if item.is_file() else 0,
                'modified': item_stat.st_mtime,
                'is_dir': item.is_dir()
            }
            
            if item.is_dir():
                directories.append(item_info)
            else:
                files.append(item_info)
    except Exception as e:
        flash(f'Error reading directory: {str(e)}', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    return render_template(
        'scan_files.html',
        scan=scan,
        files=files,
        directories=directories,
        output_dir=scan.output_dir,
        current_subpath=subpath,
        breadcrumbs=breadcrumbs
    )

@bp.route('/<int:scan_id>/view-file/<path:filename>')
@login_required
def view_file(scan_id, filename):
    """View a file from the scan output directory"""
    scan = db.session.get(Scan, scan_id)
    if not scan or not scan.output_dir:
        abort(404)
    
    # Check access permission
    if not check_scan_access(scan):
        abort(403)
    
    file_path = Path(scan.output_dir) / filename
    
    # Prevent directory traversal
    try:
        file_path = file_path.resolve()
        output_dir = Path(scan.output_dir).resolve()
        if not str(file_path).startswith(str(output_dir)):
            abort(403)
    except Exception:
        abort(403)
    
    if not file_path.exists() or not file_path.is_file():
        abort(404)
    
    # Determine MIME type based on file extension
    mime_type = None
    extension = file_path.suffix.lower()
    
    if extension == '.json':
        mime_type = 'application/json'
    elif extension == '.html':
        mime_type = 'text/html'
    elif extension == '.txt':
        mime_type = 'text/plain'
    elif extension == '.css':
        mime_type = 'text/css'
    elif extension == '.js':
        mime_type = 'application/javascript'
    elif extension == '.xml':
        mime_type = 'application/xml'
    elif extension in ['.jpg', '.jpeg']:
        mime_type = 'image/jpeg'
    elif extension == '.png':
        mime_type = 'image/png'
    elif extension == '.gif':
        mime_type = 'image/gif'
    elif extension == '.svg':
        mime_type = 'image/svg+xml'
    elif extension == '.webp':
        mime_type = 'image/webp'
    elif extension == '.avif':
        mime_type = 'image/avif'
    else:
        # Default to plain text for unknown types
        mime_type = 'text/plain'
    
    return send_file(file_path, mimetype=mime_type)

@bp.route('/<int:scan_id>/regenerate-report', methods=['POST'])
@login_required
def regenerate_report(scan_id):
    """Regenerate the HTML report for a completed scan"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Check access permission (need edit permission)
    has_access, permission = check_scan_access(scan, 'edit')
    if not has_access:
        flash('You do not have permission to regenerate this report', 'danger')
        return redirect(url_for('scans.list'))
    
    if not scan.output_dir:
        flash('No output directory found for this scan', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    # Check if output directory exists
    output_path = Path(scan.output_dir)
    if not output_path.exists():
        flash('Output directory does not exist', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    # Call the regenerate report task
    from app.tasks import regenerate_report_task
    try:
        task = regenerate_report_task.delay(scan_id)
        flash(f'Report regeneration started for {scan.target}', 'info')
    except Exception as e:
        flash(f'Error starting report regeneration: {str(e)}', 'danger')
    
    return redirect(url_for('scans.detail', scan_id=scan_id))

@bp.route('/<int:scan_id>/rerun', methods=['POST'])
@login_required
def rerun(scan_id):
    """Re-run a scan (full re-scan or report-only) with optional AI summary generation."""
    original_scan = db.session.get(Scan, scan_id)
    if not original_scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))

    has_access, permission = check_scan_access(original_scan, 'edit')
    if not has_access:
        flash('You do not have permission to re-run this scan', 'danger')
        return redirect(url_for('scans.list'))

    rerun_mode = request.form.get('rerun_mode', 'full')
    gen_ai = request.form.get('generate_ai_summary') == '1'

    # --- Report-only: regenerate report + optionally AI summary ---
    if rerun_mode == 'report_only':
        if original_scan.status != 'completed' or not original_scan.output_dir:
            flash('Report-only mode requires a completed scan with results.', 'warning')
            return redirect(url_for('scans.detail', scan_id=scan_id))

        from app.tasks import regenerate_report_task
        try:
            regenerate_report_task.delay(scan_id, generate_ai_summary=gen_ai)
            msg = f'Report regeneration started for {original_scan.target}.'
            if gen_ai:
                msg += ' AI summary will be embedded in the report.'
            flash(msg, 'info')
        except Exception as e:
            flash(f'Error starting report regeneration: {str(e)}', 'danger')
            return redirect(url_for('scans.detail', scan_id=scan_id))

        return redirect(url_for('scans.detail', scan_id=scan_id))

    # --- Full re-scan ---
    if original_scan.scan_mode == 'active' and not current_user.can_run_active_scans:
        flash('You do not have permission to run active scans. Only Power Users and Admins can run active scans.', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))

    new_scan = Scan(
        user_id=current_user.id,
        target=original_scan.target,
        scan_mode=original_scan.scan_mode,
        plugins=original_scan.plugins,
        parallel=original_scan.parallel,
        verbose=original_scan.verbose,
        dry_run=original_scan.dry_run,
        generate_ai_summary=gen_ai,
        status='pending',
        config_json=original_scan.config_json,
    )

    db.session.add(new_scan)
    db.session.commit()

    flash(f'Re-running scan for {new_scan.target}.', 'info')

    from app.tasks import execute_scan_task
    try:
        task = execute_scan_task.delay(
            new_scan.id,
            new_scan.target,
            new_scan.scan_mode,
            plugins=new_scan.plugin_list if new_scan.plugins else None,
            parallel=new_scan.parallel,
            verbose=new_scan.verbose,
            dry_run=new_scan.dry_run,
        )
        new_scan.celery_task_id = task.id
        db.session.commit()
    except Exception as e:
        flash(f'Error starting scan: {str(e)}', 'danger')

    return redirect(url_for('scans.detail', scan_id=new_scan.id))


# ============================================================================
# BULK OPERATIONS
# ============================================================================

@bp.route('/bulk', methods=['POST'])
@login_required
def bulk_action():
    """Bulk delete or re-run selected scans."""
    action = request.form.get('action')
    scan_ids = request.form.getlist('scan_ids[]', type=int)

    if not scan_ids:
        flash('No scans selected.', 'warning')
        return redirect(url_for('scans.list'))

    if action == 'delete':
        deleted = 0
        for scan_id in scan_ids:
            scan = db.session.get(Scan, scan_id)
            if not scan:
                continue
            has_access, _ = check_scan_access(scan, 'edit')
            if not has_access:
                continue

            output_dir = scan.output_dir
            AISummary.query.filter_by(scan_id=scan_id).delete()
            ScanShare.query.filter_by(scan_id=scan_id).delete()
            ZapScanProgress.query.filter_by(scan_id=scan_id).delete()
            cloud = CloudScan.query.filter_by(scan_id=scan_id).first()
            if cloud:
                from app.models import CloudOrphan
                CloudOrphan.query.filter_by(cloud_scan_id=cloud.id).delete()
                db.session.delete(cloud)
            db.session.delete(scan)
            db.session.commit()

            if output_dir:
                output_path = Path(output_dir)
                if output_path.exists() and output_path.is_dir():
                    try:
                        shutil.rmtree(output_path)
                    except Exception:
                        pass
            deleted += 1

        flash(f'Deleted {deleted} scan(s).', 'success')

    elif action == 'rerun':
        rerun_mode = request.form.get('rerun_mode', 'full')
        gen_ai = request.form.get('generate_ai_summary') == '1'

        from app.tasks import execute_scan_task, regenerate_report_task
        queued = 0
        for scan_id in scan_ids:
            scan = db.session.get(Scan, scan_id)
            if not scan:
                continue
            has_access, _ = check_scan_access(scan, 'edit')
            if not has_access:
                continue

            if rerun_mode == 'report_only':
                if scan.status != 'completed' or not scan.output_dir:
                    continue
                try:
                    regenerate_report_task.delay(scan_id, generate_ai_summary=gen_ai)
                    queued += 1
                except Exception:
                    pass
            else:
                if scan.scan_mode == 'active' and not current_user.can_run_active_scans:
                    continue
                new_scan = Scan(
                    user_id=current_user.id,
                    target=scan.target,
                    scan_mode=scan.scan_mode,
                    plugins=scan.plugins,
                    parallel=scan.parallel,
                    verbose=scan.verbose,
                    dry_run=scan.dry_run,
                    generate_ai_summary=gen_ai,
                    status='pending',
                    config_json=scan.config_json,
                )
                db.session.add(new_scan)
                db.session.commit()
                try:
                    task = execute_scan_task.delay(
                        new_scan.id, new_scan.target, new_scan.scan_mode,
                        plugins=new_scan.plugin_list if new_scan.plugins else None,
                        parallel=new_scan.parallel,
                        verbose=new_scan.verbose,
                        dry_run=new_scan.dry_run,
                    )
                    new_scan.celery_task_id = task.id
                    db.session.commit()
                    queued += 1
                except Exception:
                    pass

        flash(f'Queued {queued} scan(s) for re-run.', 'success')
    else:
        flash('Unknown action.', 'danger')

    return redirect(url_for('scans.list'))


# ============================================================================
# CSV EXPORT
# ============================================================================

@bp.route('/export.csv')
@login_required
def export_csv():
    """Export scan list as CSV (respects same filters as list view)."""
    status_filter = request.args.get('status', '')
    target_filter = request.args.get('target', '')
    tag_filter = request.args.get('tag', '').strip()
    batch_id_filter = request.args.get('batch_id', '').strip()

    if current_user.is_admin:
        query = Scan.query
    else:
        query = Scan.query.filter_by(user_id=current_user.id)

    if status_filter:
        query = query.filter(Scan.status == status_filter)
    if target_filter:
        query = query.filter(Scan.target.contains(target_filter))
    if tag_filter:
        query = query.filter(Scan.tags.contains(tag_filter))
    if batch_id_filter:
        query = query.filter(Scan.batch_id == batch_id_filter)

    scans = query.order_by(Scan.started_at.desc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['ID', 'Target', 'Mode', 'Status', 'Started', 'Completed',
                     'Duration(s)', 'Plugins', 'Tags', 'Notes'])
    for s in scans:
        writer.writerow([
            s.id,
            s.target,
            s.scan_mode,
            s.status,
            s.started_at.strftime('%Y-%m-%d %H:%M:%S') if s.started_at else '',
            s.completed_at.strftime('%Y-%m-%d %H:%M:%S') if s.completed_at else '',
            round(s.duration, 1) if s.duration else '',
            s.plugins or '',
            s.tags or '',
            (s.notes or '').replace('\n', ' '),
        ])

    filename = f'kast-scans-{datetime.utcnow().strftime("%Y%m%d")}.csv'
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


# ============================================================================
# LIVE STATUS POLLING API
# ============================================================================

@bp.route('/api/statuses')
@login_required
def api_statuses():
    """Batch status endpoint for live polling on the scan history page.

    GET /scans/api/statuses?ids=1,2,3
    Returns {str(id): {status, duration_s, has_report}, ...} for IDs the
    current user is allowed to see.  Capped at 50 IDs per request.
    """
    raw = request.args.get('ids', '')
    try:
        scan_ids = [int(x) for x in raw.split(',') if x.strip()]
    except ValueError:
        return jsonify({}), 400

    scan_ids = scan_ids[:50]
    if not scan_ids:
        return jsonify({})

    if current_user.is_admin:
        scans = Scan.query.filter(Scan.id.in_(scan_ids)).all()
    else:
        scans = Scan.query.filter(
            Scan.id.in_(scan_ids),
            Scan.user_id == current_user.id
        ).all()

    result = {}
    for scan in scans:
        result[str(scan.id)] = {
            'status': scan.status,
            'duration_s': scan.duration,
            'has_report': bool(scan.output_dir and scan.status == 'completed'),
        }
    return jsonify(result)


# ============================================================================
# CLONE SCAN
# ============================================================================

@bp.route('/<int:scan_id>/clone')
@login_required
def clone(scan_id):
    """Redirect to home page with scan fields pre-filled for cloning."""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found.', 'danger')
        return redirect(url_for('scans.list'))
    if not check_scan_access_simple(scan):
        flash('You do not have permission to clone this scan.', 'danger')
        return redirect(url_for('scans.list'))
    return redirect(url_for('main.index', clone=scan_id))


# ============================================================================
# NOTES & TAGS AJAX SAVE
# ============================================================================

@bp.route('/<int:scan_id>/notes', methods=['POST'])
@login_required
def save_notes(scan_id):
    """Save SA notes on a scan (owner / editor / admin)."""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        return jsonify({'ok': False, 'error': 'Not found'}), 404
    has_access, _ = check_scan_access(scan, 'edit')
    if not has_access:
        return jsonify({'ok': False, 'error': 'Permission denied'}), 403
    data = request.get_json(silent=True) or {}
    scan.notes = data.get('notes', '')
    db.session.commit()
    return jsonify({'ok': True})


@bp.route('/<int:scan_id>/tags', methods=['POST'])
@login_required
def save_tags(scan_id):
    """Save comma-separated tags on a scan (owner / editor / admin)."""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        return jsonify({'ok': False, 'error': 'Not found'}), 404
    has_access, _ = check_scan_access(scan, 'edit')
    if not has_access:
        return jsonify({'ok': False, 'error': 'Permission denied'}), 403
    data = request.get_json(silent=True) or {}
    raw = data.get('tags', '')
    # Normalise: strip whitespace around each tag, drop empties, rejoin
    tags = ','.join(t.strip() for t in raw.split(',') if t.strip())
    scan.tags = tags or None
    db.session.commit()
    return jsonify({'ok': True})


# ============================================================================
# PHASE 4: SHARING & COLLABORATION ROUTES
# ============================================================================

@bp.route('/<int:scan_id>/share/user', methods=['POST'])
@login_required
def share_with_user(scan_id):
    """Share scan with specific user"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Only owner or admin can share
    has_access, permission = check_scan_access(scan, 'edit')
    if not has_access:
        flash('You do not have permission to share this scan', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    form = ShareWithUserForm()
    # Populate user choices (exclude owner and current shares)
    active_users = User.query.filter(
        User.id != scan.user_id,
        User.is_active == True
    ).all()
    form.user_id.choices = [(u.id, f"{u.username} ({u.email})") for u in active_users]
    
    if form.validate_on_submit():
        # Check if already shared
        existing = ScanShare.query.filter_by(
            scan_id=scan_id,
            shared_with_user_id=form.user_id.data
        ).first()
        
        if existing:
            # Update existing share
            existing.permission_level = form.permission_level.data
            if form.expires_in_days.data > 0:
                existing.expires_at = datetime.utcnow() + timedelta(days=form.expires_in_days.data)
            else:
                existing.expires_at = None
            db.session.commit()
            flash('Share updated successfully', 'success')
        else:
            # Calculate expiration
            expires_at = None
            if form.expires_in_days.data > 0:
                expires_at = datetime.utcnow() + timedelta(days=form.expires_in_days.data)
            
            # Create share
            share = ScanShare(
                scan_id=scan_id,
                shared_with_user_id=form.user_id.data,
                permission_level=form.permission_level.data,
                created_by=current_user.id,
                expires_at=expires_at
            )
            db.session.add(share)
            db.session.commit()
            
            # Log the action
            shared_user = db.session.get(User, form.user_id.data)
            AuditLog.log(
                user_id=current_user.id,
                action='share_scan',
                resource_type='scan',
                resource_id=scan_id,
                details=f'Shared with user {shared_user.username} ({form.permission_level.data})'
            )
            
            flash(f'Scan shared successfully with {shared_user.username}', 'success')
    else:
        for field, errors in form.errors.items():
            for error in errors:
                flash(f'{field}: {error}', 'danger')
    
    return redirect(url_for('scans.detail', scan_id=scan_id))


@bp.route('/<int:scan_id>/share/public', methods=['POST'])
@login_required
def generate_public_link(scan_id):
    """Generate public sharing link.

    DISABLED FOR 2.0. The feature was never functional end to end: this
    endpoint minted a token, stored it on a ScanShare row, wrote an AuditLog
    entry and flashed "Public link generated successfully" -- but no route
    ever consumed the token and no URL was ever surfaced in the UI, so the
    user got a success message and no link. See
    docs/development/V2.0_RELEASE_DEFECTS.md.

    Refused here rather than left reachable so a stale client or bookmark
    cannot keep minting dead tokens and bogus audit entries. The UI tab is
    removed in templates/scan_detail.html. Flip PUBLIC_SHARE_LINKS_ENABLED
    back on together with a route that consumes the token, not before.
    """
    if not PUBLIC_SHARE_LINKS_ENABLED:
        flash('Public sharing links are not available in this version. '
              'Share the scan with a specific user instead.', 'info')
        return redirect(url_for('scans.detail', scan_id=scan_id))

    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Only owner or admin can create public links
    has_access, permission = check_scan_access(scan, 'edit')
    if not has_access:
        flash('You do not have permission to create public links for this scan', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    form = GeneratePublicLinkForm()
    
    if form.validate_on_submit():
        # Check if public link already exists
        existing = ScanShare.query.filter_by(
            scan_id=scan_id,
            shared_with_user_id=None  # Public share
        ).first()
        
        if existing and not existing.is_expired():
            flash('A public link already exists for this scan', 'warning')
        else:
            # Calculate expiration
            expires_at = datetime.utcnow() + timedelta(days=form.expires_in_days.data)
            
            # Generate unique token
            token = ScanShare.generate_token()
            
            # Create public share
            share = ScanShare(
                scan_id=scan_id,
                shared_with_user_id=None,  # Public share
                permission_level='view',  # Public links are view-only
                share_token=token,
                created_by=current_user.id,
                expires_at=expires_at
            )
            db.session.add(share)
            db.session.commit()
            
            # Log the action
            AuditLog.log(
                user_id=current_user.id,
                action='create_public_link',
                resource_type='scan',
                resource_id=scan_id,
                details=f'Created public link (expires in {form.expires_in_days.data} days)'
            )
            
            flash('Public link generated successfully', 'success')
    else:
        for field, errors in form.errors.items():
            for error in errors:
                flash(f'{field}: {error}', 'danger')
    
    return redirect(url_for('scans.detail', scan_id=scan_id))


@bp.route('/<int:scan_id>/share/<int:share_id>/revoke', methods=['POST'])
@login_required
def revoke_share(scan_id, share_id):
    """Revoke a share"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Only owner or admin can revoke shares
    has_access, permission = check_scan_access(scan, 'edit')
    if not has_access:
        flash('You do not have permission to revoke shares for this scan', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    share = db.session.get(ScanShare, share_id)
    if not share or share.scan_id != scan_id:
        flash('Share not found', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    # Log the action before deletion
    if share.is_public():
        details = 'Revoked public link'
    else:
        shared_user = share.shared_with_user
        details = f'Revoked share with user {shared_user.username if shared_user else "Unknown"}'
    
    AuditLog.log(
        user_id=current_user.id,
        action='revoke_share',
        resource_type='scan',
        resource_id=scan_id,
        details=details
    )
    
    # Delete the share
    db.session.delete(share)
    db.session.commit()
    
    flash('Share revoked successfully', 'success')
    return redirect(url_for('scans.detail', scan_id=scan_id))


@bp.route('/<int:scan_id>/shares')
@login_required
def list_shares(scan_id):
    """List all shares for a scan (API endpoint)"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        return jsonify({'error': 'Scan not found'}), 404
    
    # Only owner or admin can list shares
    has_access, permission = check_scan_access(scan, 'edit')
    if not has_access:
        return jsonify({'error': 'Permission denied'}), 403
    
    shares = ScanShare.query.filter_by(scan_id=scan_id).all()
    
    return jsonify({
        'shares': [share.to_dict() for share in shares]
    })


@bp.route('/<int:scan_id>/transfer', methods=['POST'])
@login_required
def transfer_ownership(scan_id):
    """Transfer scan ownership to another user"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Only owner or admin can transfer ownership
    if not current_user.is_admin and scan.user_id != current_user.id:
        flash('You do not have permission to transfer ownership of this scan', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    form = TransferOwnershipForm()
    # Populate user choices (exclude current owner)
    active_users = User.query.filter(
        User.id != scan.user_id,
        User.is_active == True
    ).all()
    form.new_owner_id.choices = [(u.id, f"{u.username} ({u.email})") for u in active_users]
    
    if form.validate_on_submit():
        old_owner_id = scan.user_id
        old_owner = db.session.get(User, old_owner_id)
        new_owner = db.session.get(User, form.new_owner_id.data)
        
        # Transfer ownership
        scan.user_id = form.new_owner_id.data
        db.session.commit()
        
        # Log the action
        AuditLog.log(
            user_id=current_user.id,
            action='transfer_ownership',
            resource_type='scan',
            resource_id=scan_id,
            details=f'Transferred from {old_owner.username if old_owner else "Unknown"} to {new_owner.username}'
        )
        
        flash(f'Scan ownership transferred to {new_owner.username}', 'success')
    else:
        for field, errors in form.errors.items():
            for error in errors:
                flash(f'{field}: {error}', 'danger')
    
    return redirect(url_for('scans.detail', scan_id=scan_id))


# ============================================================================
# EMAIL FUNCTIONALITY
# ============================================================================

@bp.route('/<int:scan_id>/send-email', methods=['POST'])
@login_required
def send_email(scan_id):
    """Send scan report via email"""
    from app.models import SystemSettings
    from app.email import parse_email_list
    from app.tasks import send_report_email_task
    
    scan = db.session.get(Scan, scan_id)
    if not scan:
        return jsonify({'success': False, 'error': 'Scan not found'}), 404
    
    # Check access permission
    if not check_scan_access_simple(scan):
        return jsonify({'success': False, 'error': 'Permission denied'}), 403
    
    # Check if scan is completed
    if scan.status != 'completed':
        return jsonify({'success': False, 'error': 'Scan must be completed before sending report'}), 400
    
    # Check if email is enabled
    email_enabled = SystemSettings.get_setting('email_enabled', False)
    if not email_enabled:
        return jsonify({'success': False, 'error': 'Email functionality is disabled'}), 400
    
    # Get and validate recipients
    recipients_str = request.form.get('recipients', '').strip()
    if not recipients_str:
        return jsonify({'success': False, 'error': 'No recipients specified'}), 400
    
    # Parse and validate email addresses
    recipients = parse_email_list(recipients_str)
    if not recipients:
        return jsonify({'success': False, 'error': 'No valid email addresses provided'}), 400
    
    # Limit number of recipients (prevent abuse)
    max_recipients = 10
    if len(recipients) > max_recipients:
        return jsonify({'success': False, 'error': f'Maximum {max_recipients} recipients allowed'}), 400
    
    # Get include_zip parameter
    include_zip = request.form.get('include_zip', 'false').lower() == 'true'
    
    try:
        # Queue email sending task
        task = send_report_email_task.delay(scan_id, recipients, current_user.id, include_zip)
        
        return jsonify({
            'success': True,
            'message': f'Email queued for delivery to {len(recipients)} recipient(s)',
            'task_id': task.id,
            'recipients_count': len(recipients)
        })
    
    except Exception as e:
        return jsonify({'success': False, 'error': f'Failed to queue email: {str(e)}'}), 500


# ============================================================================
# EXECUTION LOG VIEWING & DOWNLOADING
# ============================================================================

@bp.route('/<int:scan_id>/execution-log')
@login_required
def view_execution_log(scan_id):
    """View the full KAST execution log"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        flash('Scan not found', 'danger')
        return redirect(url_for('scans.list'))
    
    # Check access permission
    if not check_scan_access_simple(scan):
        flash('You do not have permission to view this scan\'s execution log', 'danger')
        return redirect(url_for('scans.list'))
    
    if not scan.execution_log_path:
        flash('No execution log available for this scan', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    log_path = Path(scan.execution_log_path)
    
    if not log_path.exists():
        flash('Execution log file not found', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    # Read log file
    try:
        with open(log_path, 'r') as f:
            log_content = f.read()
    except Exception as e:
        flash(f'Error reading log file: {str(e)}', 'danger')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    return render_template(
        'scan_execution_log.html',
        scan=scan,
        log_content=log_content
    )


@bp.route('/<int:scan_id>/execution-log/download')
@login_required
def download_execution_log(scan_id):
    """Download the full KAST execution log"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        abort(404)
    
    # Check access permission
    if not check_scan_access_simple(scan):
        abort(403)
    
    if not scan.execution_log_path:
        flash('No execution log available for this scan', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    log_path = Path(scan.execution_log_path)
    
    if not log_path.exists():
        flash('Execution log file not found', 'warning')
        return redirect(url_for('scans.detail', scan_id=scan_id))
    
    download_name = f'kast_execution_log_{scan.target}_{scan.id}.log'
    
    return send_file(
        log_path,
        as_attachment=True,
        download_name=download_name,
        mimetype='text/plain'
    )
