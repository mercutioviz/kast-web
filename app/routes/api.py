from flask import Blueprint, jsonify, request
from flask_login import login_required, current_user
from app import db
from app.models import Scan, ScanResult, User

bp = Blueprint('api', __name__, url_prefix='/api')


def _can_access_scan(scan):
    """Return True if the current user may read this scan."""
    return scan.user_id == current_user.id or current_user.role in ('admin', 'power_user')


def _json_error(message, status_code):
    """Return a consistent JSON error response: {"error": message}."""
    return jsonify({'error': message}), status_code


def _ensure_plugin_started(scan_id, plugin_name):
    """Find-or-create the ScanResult row for (scan_id, plugin_name) and stamp
    started_at the first time this plugin is observed in progress. Returns the row.
    """
    from datetime import datetime

    result = ScanResult.query.filter_by(scan_id=scan_id, plugin_name=plugin_name).first()
    if result is None:
        result = ScanResult(scan_id=scan_id, plugin_name=plugin_name, status='running')
        db.session.add(result)
    if result.started_at is None:
        result.started_at = datetime.utcnow()
        db.session.commit()
    return result


@bp.route('/scans', methods=['GET'])
@login_required
def get_scans():
    """API endpoint to get list of scans"""
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    status = request.args.get('status', '')

    query = Scan.query
    if current_user.role not in ('admin', 'power_user'):
        query = query.filter(Scan.user_id == current_user.id)
    if status:
        query = query.filter(Scan.status == status)

    query = query.order_by(Scan.started_at.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    return jsonify({
        'scans': [scan.to_dict() for scan in pagination.items],
        'total': pagination.total,
        'pages': pagination.pages,
        'current_page': page
    })

@bp.route('/scans/<int:scan_id>', methods=['GET'])
@login_required
def get_scan(scan_id):
    """API endpoint to get a specific scan"""
    scan = db.session.get(Scan, scan_id)
    if not scan:
        return _json_error('Scan not found', 404)
    if not _can_access_scan(scan):
        return _json_error('Forbidden', 403)

    results = [result.to_dict() for result in scan.results.all()]

    return jsonify({
        'scan': scan.to_dict(),
        'results': results
    })

@bp.route('/scans/<int:scan_id>/status', methods=['GET'])
@login_required
def get_scan_status(scan_id):
    """API endpoint to get scan status and results (for polling)"""
    from pathlib import Path
    import json
    from datetime import datetime
    import logging

    logger = logging.getLogger(__name__)

    scan = db.session.get(Scan, scan_id)
    if not scan:
        return _json_error('Scan not found', 404)
    if not _can_access_scan(scan):
        return _json_error('Forbidden', 403)

    logger.debug(f"Scan status: {scan.status}, target: {scan.target}")
    logger.debug(f"Output directory: {scan.output_dir}")
    
    # Parse any new results during the scan
    if scan.status == 'running' and scan.output_dir:
        logger.debug("Scan is running, parsing any new results...")
        from app.tasks import parse_scan_results
        parse_scan_results(scan_id, scan.output_dir)
    
    # Get all results for this scan from database
    db_results = {result.plugin_name: result.to_dict() for result in scan.results.all()}
    logger.debug(f"Database results count: {len(db_results)}")
    logger.debug(f"Database results plugins: {list(db_results.keys())}")
    
    # Build plugin status list based on file existence
    plugin_statuses = []
    output_dir = Path(scan.output_dir) if scan.output_dir else None
    
    if output_dir:
        logger.debug(f"Checking output directory: {output_dir}")
        if output_dir.exists():
            logger.debug(f"Output directory EXISTS")
            # List all files in the directory for debugging
            try:
                all_files = sorted([f.name for f in output_dir.iterdir() if f.is_file()])
                logger.debug(f"Files in output directory ({len(all_files)}): {all_files}")
            except Exception as e:
                logger.error(f"Error listing directory contents: {e}")
        else:
            logger.warning(f"Output directory DOES NOT EXIST yet")
    else:
        logger.warning("No output directory set for this scan")
    
    # Determine which plugins to check
    if scan.plugins:
        # Specific plugins were selected
        plugin_list = scan.plugin_list
        logger.debug(f"Using SPECIFIC plugins from scan config: {plugin_list}")
    elif output_dir and output_dir.exists():
        # No specific plugins - scan all files in output directory
        # Only look for files matching the pattern: plugin.json or plugin_processed.json
        logger.debug("No specific plugins configured - discovering from output directory")
        plugin_set = set()
        for json_file in output_dir.glob("*.json"):
            filename = json_file.name
            logger.debug(f"Examining file: {filename}")
            # Skip non-plugin files
            if filename == 'kast_report.json':
                logger.debug(f"  -> Skipping kast_report.json")
                continue
            # Only consider files ending with .json or _processed.json
            if filename.endswith('_processed.json'):
                plugin_name = filename[:-len('_processed.json')]
                logger.debug(f"  -> Found processed file for plugin: {plugin_name}")
            elif filename.endswith('.json') and not '_' in filename[:-5]:
                # Only accept simple plugin.json files (no underscores before .json)
                plugin_name = filename[:-len('.json')]
                logger.debug(f"  -> Found raw file for plugin: {plugin_name}")
            else:
                # Skip files with other patterns (like subfinder_tmp.json)
                logger.debug(f"  -> Skipping file (pattern doesn't match)")
                continue
            plugin_set.add(plugin_name)
        plugin_list = sorted(plugin_set)
        logger.debug(f"Discovered {len(plugin_list)} plugins from files: {plugin_list}")
    else:
        # No plugins specified and no output directory yet
        logger.debug("No plugins configured and no output directory - empty plugin list")
        plugin_list = []
    
    # Terminal statuses kast reported for plugins that produced no output files
    # (e.g. "unavailable" when the plugin's tool is missing from PATH). Only
    # consulted when no files are present, so file presence stays authoritative.
    from app.utils import read_kast_info_plugin_statuses
    kast_info_statuses = read_kast_info_plugin_statuses(output_dir)
    if kast_info_statuses:
        logger.debug(f"kast_info.json terminal statuses: {kast_info_statuses}")

    # Check status for each plugin
    logger.debug(f"Checking status for {len(plugin_list)} plugins...")
    for plugin in plugin_list:
        logger.debug(f"--- Plugin: {plugin} ---")
        plugin_status = {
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
            txt_file = output_dir / f"{plugin}.txt"
            log_file = output_dir / f"{plugin}_plugin.log"
            
            # Special handling for ZAP plugin - check for progress file
            zap_progress_file = None
            if plugin == 'zap':
                zap_progress_file = output_dir / 'zap_scan_progress.json'
                logger.debug(f"  Checking ZAP progress file: {zap_progress_file.name} -> exists={zap_progress_file.exists()}")
            
            logger.debug(f"  Checking processed file: {processed_file.name} -> exists={processed_file.exists()}")
            logger.debug(f"  Checking raw file: {raw_file.name} -> exists={raw_file.exists()}")
            logger.debug(f"  Checking txt file: {txt_file.name} -> exists={txt_file.exists()}")
            logger.debug(f"  Checking log file: {log_file.name} -> exists={log_file.exists()}")
            
            if processed_file.exists():
                # Plugin completed
                plugin_status['status'] = 'completed'
                logger.debug(f"  Status: COMPLETED (processed file exists)")
                # Get data from database if available
                if plugin in db_results:
                    plugin_status['findings_count'] = db_results[plugin]['findings_count']
                    plugin_status['executed_at'] = db_results[plugin]['executed_at']
                    plugin_status['started_at'] = db_results[plugin]['started_at']
                    plugin_status['duration_seconds'] = db_results[plugin]['duration_seconds']
                    logger.debug(f"  Database data: {db_results[plugin]['findings_count']} findings")
                else:
                    logger.debug(f"  No database entry found for this plugin yet")
            elif raw_file.exists() or txt_file.exists() or log_file.exists() or (zap_progress_file and zap_progress_file.exists()):
                # Plugin in progress - check for any file indicating execution
                # For ZAP, also check for the progress file
                plugin_status['status'] = 'in_progress'
                started = _ensure_plugin_started(scan.id, plugin)
                plugin_status['started_at'] = started.started_at.isoformat() if started.started_at else None
                if zap_progress_file and zap_progress_file.exists():
                    logger.debug(f"  Status: IN_PROGRESS (ZAP progress file found)")
                else:
                    logger.debug(f"  Status: IN_PROGRESS (found intermediate files)")
            elif plugin in kast_info_statuses:
                # No output files, but kast finished and recorded why this
                # plugin produced nothing (unavailable / failed / skipped).
                plugin_status['status'] = kast_info_statuses[plugin]
                logger.debug(
                    f"  Status: {plugin_status['status'].upper()} (from kast_info.json)"
                )
            else:
                # Status remains 'pending'
                logger.debug(f"  Status: PENDING (no files found)")
        else:
            logger.debug(f"  Status: PENDING (output directory not available)")
        
        plugin_statuses.append(plugin_status)
        logger.debug(f"  Final status: {plugin_status['status']}")
    
    response = {
        'scan_id': scan.id,
        'status': scan.status,
        'target': scan.target,
        'started_at': scan.started_at.isoformat() if scan.started_at else None,
        'completed_at': scan.completed_at.isoformat() if scan.completed_at else None,
        'duration': scan.duration,
        'error_message': scan.error_message,
        'results': plugin_statuses,
        'results_count': len(plugin_statuses)
    }
    
    # Check for ZAP progress data
    zap_progress_data = None
    if 'zap' in plugin_list and output_dir and output_dir.exists():
        logger.debug("Checking for ZAP progress data...")
        
        # Look for progress file (during scan) or final progress file (after completion)
        progress_file = output_dir / 'zap_scan_progress.json'
        final_progress_file = output_dir / 'zap_scan_final_progress.json'
        
        zap_progress_file = None
        if progress_file.exists():
            zap_progress_file = progress_file
            logger.debug(f"Found active ZAP progress file: {progress_file}")
        elif final_progress_file.exists():
            zap_progress_file = final_progress_file
            logger.debug(f"Found final ZAP progress file: {final_progress_file}")
        
        if zap_progress_file:
            try:
                with open(zap_progress_file, 'r') as f:
                    zap_data = json.load(f)
                
                # Extract current phase from job_updates
                current_phase = "Unknown"
                job_updates = zap_data.get('job_updates', [])
                if job_updates:
                    last_update = job_updates[-1]
                    if 'spider' in last_update.lower():
                        if 'finished' in last_update.lower():
                            current_phase = "Spider Complete"
                        else:
                            current_phase = "Spider"
                    elif 'activescan' in last_update.lower() or 'active scan' in last_update.lower():
                        if 'finished' in last_update.lower():
                            current_phase = "Active Scan Complete"
                        else:
                            current_phase = "Active Scan"
                    elif 'passivescan' in last_update.lower() or 'passive scan' in last_update.lower():
                        if 'finished' in last_update.lower():
                            current_phase = "Passive Scan Complete"
                        else:
                            current_phase = "Passive Scan"
                    else:
                        current_phase = "Initializing"
                
                # Build progress data
                progress = zap_data.get('progress', {})
                alerts = zap_data.get('alerts', {})
                by_risk = alerts.get('by_risk', {}).get('alertsSummary', {})
                
                zap_progress_data = {
                    'available': True,
                    'scan_started': zap_data.get('scan_started'),
                    'last_updated': zap_data.get('last_updated'),
                    'elapsed_seconds': zap_data.get('elapsed_seconds', 0),
                    'status': zap_data.get('status', 'unknown'),
                    'progress': {
                        'spider_percent': progress.get('spider_percent', 0),
                        'active_scan_percent': progress.get('active_scan_percent', 0),
                        'passive_scan_queue': progress.get('passive_scan_queue', 0)
                    },
                    'alerts': {
                        'total': alerts.get('total', 0),
                        'Critical': by_risk.get('Critical', 0),
                        'High': by_risk.get('High', 0),
                        'Medium': by_risk.get('Medium', 0),
                        'Low': by_risk.get('Low', 0),
                        'Informational': by_risk.get('Informational', 0)
                    },
                    'job_updates': job_updates,
                    'current_phase': current_phase,
                    'warnings': zap_data.get('warnings', []),
                    'errors': zap_data.get('errors', [])
                }
                
                logger.info(f"ZAP progress data parsed: phase={current_phase}, elapsed={zap_progress_data['elapsed_seconds']}s, alerts={zap_progress_data['alerts']['total']}")
                
            except Exception as e:
                logger.error(f"Error parsing ZAP progress file: {e}")
                zap_progress_data = {'available': False, 'error': str(e)}
        else:
            logger.debug("No ZAP progress file found")
    
    # Add ZAP progress to response if available
    if zap_progress_data:
        response['zap_progress'] = zap_progress_data

    # Check for related_sites (httpx) progress data
    related_sites_progress_data = None
    if 'related_sites' in plugin_list and output_dir and output_dir.exists():
        progress_file = output_dir / 'related_sites_progress.json'
        if progress_file.exists():
            try:
                with open(progress_file, 'r') as f:
                    rs_data = json.load(f)
                related_sites_progress_data = {
                    'available': True,
                    'phase': rs_data.get('phase', 'unknown'),
                    'last_updated': rs_data.get('last_updated'),
                    'total_subdomains': rs_data.get('total_subdomains'),
                    'scanned_domain': rs_data.get('scanned_domain'),
                    'ports': rs_data.get('ports'),
                }
                logger.debug(f"Related sites progress parsed: phase={related_sites_progress_data['phase']}")
            except Exception as e:
                logger.error(f"Error parsing related_sites progress file: {e}")
                related_sites_progress_data = {'available': False, 'error': str(e)}

    if related_sites_progress_data:
        response['related_sites_progress'] = related_sites_progress_data

    # Check for katana (crawl) progress data
    katana_progress_data = None
    if 'katana' in plugin_list and output_dir and output_dir.exists():
        progress_file = output_dir / 'katana_progress.json'
        if progress_file.exists():
            try:
                with open(progress_file, 'r') as f:
                    katana_data = json.load(f)
                katana_progress_data = {
                    'available': True,
                    'status': katana_data.get('status', 'unknown'),
                    'urls_found': katana_data.get('urls_found', 0),
                    'stalled_seconds': katana_data.get('stalled_seconds', 0),
                    'last_updated': katana_data.get('last_updated'),
                }
                logger.debug(f"Katana progress parsed: status={katana_progress_data['status']}, urls={katana_progress_data['urls_found']}")
            except Exception as e:
                logger.error(f"Error parsing katana progress file: {e}")
                katana_progress_data = {'available': False, 'error': str(e)}

    if katana_progress_data:
        response['katana_progress'] = katana_progress_data
    
    # Log summary of response
    status_summary = {}
    for ps in plugin_statuses:
        status = ps['status']
        status_summary[status] = status_summary.get(status, 0) + 1
    logger.debug(f"Response summary: {len(plugin_statuses)} total plugins - {status_summary}")
    
    return jsonify(response)

@bp.route('/plugins', methods=['GET'])
@login_required
def get_plugins():
    """API endpoint to get available plugins"""
    from app.utils import get_available_plugins
    
    plugins = get_available_plugins()
    
    return jsonify({
        'plugins': [{'name': name, 'description': desc} for name, desc in plugins]
    })

@bp.route('/stats', methods=['GET'])
@login_required
def get_stats():
    """API endpoint to get scan statistics"""
    total_scans = Scan.query.count()
    completed_scans = Scan.query.filter(Scan.status == 'completed').count()
    failed_scans = Scan.query.filter(Scan.status == 'failed').count()
    running_scans = Scan.query.filter(Scan.status == 'running').count()
    
    return jsonify({
        'total_scans': total_scans,
        'completed': completed_scans,
        'failed': failed_scans,
        'running': running_scans
    })

@bp.route('/users/active', methods=['GET'])
@login_required
def get_active_users():
    """API endpoint to get active users for sharing"""
    users = User.query.filter_by(is_active=True).order_by(User.username).all()
    
    return jsonify({
        'users': [{
            'id': user.id,
            'username': user.username,
            'email': user.email
        } for user in users]
    })
