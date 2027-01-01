"""API views for SQLery admin - all endpoints return JSON for API-first architecture."""

import json
import logging
import os
import signal
import time
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings as django_settings
from django.core.paginator import Paginator
from django.db.models import Avg, Count, IntegerField, Max, Min, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import JsonResponse
# Old: from django.utils import timezone  (naive with USE_TZ=False, #88)
from sqlery.django_sqlery import timezone

from ..compat import get_backend
from sqlery.contract import dashboard as dash_contract
from sqlery.core import engine_watch
from sqlery.core.worker_admin import (
    is_worker_deletable,
    worker_delete_staleness_threshold_seconds,
)
from .intervention import diagnose_system_health, do_manual_intervention_direct
from .models import DaemonCommand, JobAll, JobAttempt, JobHistory, QueuedJob, ScheduledTask, Worker
from .queue_health import get_queue_health
from .utils import enqueue_task
from .views import staff_required_json, _compute_health_warnings, _get_health_warnings, _job_display_name

logger = logging.getLogger(__name__)


def _job_gone_response(job_id, wanted):
    """Response for an action on a job that is not live: 400 if it already finished (it is in
    history, which is final), else 404."""
    status = JobHistory.objects.filter(id=job_id).values_list('status', flat=True).first()
    if status is not None:
        return JsonResponse({'error': f'Job is not {wanted} (status: {status})'}, status=400)
    return JsonResponse({'error': 'Job not found'}, status=404)


@staff_required_json
def api_scheduled_tasks_list(request):
    """GET /admin/api/sqlery/tasks/

    List all scheduled tasks with job counts.

    Returns:
        JSON with tasks array containing task details and statistics
    """
    try:
        # Counts cover live and finished jobs (the union view), one subquery each.
        def _jobs_of_task(status=None):
            counted = JobAll.objects.filter(scheduled_task_id=OuterRef('pk'))
            if status:
                counted = counted.filter(status=status)
            counted = counted.order_by().values('scheduled_task_id').annotate(c=Count('id'))
            return Coalesce(Subquery(counted.values('c'), output_field=IntegerField()), 0)

        tasks = ScheduledTask.objects.annotate(
            total_jobs=_jobs_of_task(),
            failed_jobs=_jobs_of_task('failed'),
            queued_jobs=_jobs_of_task('queued'),
        ).order_by('-enabled', 'name')

        # from django.utils import timezone as _tz  # moved to top-level
        _now = timezone.now()

        data = []
        for t in tasks:
            # Null out next_run_at for disabled tasks or past-due values
            next_run = t.next_run_at
            if next_run and (not t.enabled or next_run <= _now):
                next_run = None
            data.append({
                'id': t.id,
                'name': t.name,
                'task_path': t.task_path,
                'schedule_type': t.schedule_type,
                'cron_expression': t.cron_expression,
                'interval': t.interval,
                'interval_unit': t.interval_unit,
                'repeat': t.repeat,
                'scheduled_time': t.scheduled_time.isoformat() if t.scheduled_time else None,
                'schedule_display': t.schedule_display(),
                'task_kwargs': t.task_kwargs,
                'enabled': t.enabled,
                'queue_name': t.queue_name,
                'priority': t.priority,
                'last_run_at': t.last_run_at.isoformat() if t.last_run_at else None,
                'next_run_at': next_run.isoformat() if next_run else None,
                # Numeric sort key (epoch seconds) — avoids JS date parsing issues
                'next_run_sort': next_run.timestamp() if next_run else None,
                'total_jobs': t.total_jobs,
                'failed_jobs': t.failed_jobs,
                'queued_jobs': t.queued_jobs,
            })

        return JsonResponse({'tasks': data})

    except Exception as e:
        logger.error(f"Failed to fetch tasks list: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_task_detail(request, task_id):
    """GET /admin/api/sqlery/tasks/<task_id>/

    Get detailed information about a specific task.

    Args:
        task_id: Primary key of the ScheduledTask

    Returns:
        JSON with task details, statistics, and latest job info
    """
    try:
        task = ScheduledTask.objects.get(id=task_id)
    except ScheduledTask.DoesNotExist:
        return JsonResponse({'error': 'Task not found'}, status=404)

    try:
        # Get latest job
        latest_job = task.all_jobs.order_by('-created_at').first()

        # Get job statistics (live and finished jobs)
        jobs = task.all_jobs.order_by()
        stats = {
            'total': jobs.count(),
            'queued': jobs.filter(status='queued').count(),
            'running': jobs.filter(status='running').count(),
            'success': jobs.filter(status='success').count(),
            'failed': jobs.filter(status='failed').count(),
        }

        data = {
            'id': task.id,
            'name': task.name,
            'task_path': task.task_path,
            'schedule_type': task.schedule_type,
            'cron_expression': task.cron_expression,
            'interval': task.interval,
            'interval_unit': task.interval_unit,
            'repeat': task.repeat,
            'scheduled_time': task.scheduled_time.isoformat() if task.scheduled_time else None,
            'schedule_display': task.schedule_display(),
            'task_kwargs': task.task_kwargs,
            'enabled': task.enabled,
            'queue_name': task.queue_name,
            'priority': task.priority,
            'last_run_at': task.last_run_at.isoformat() if task.last_run_at else None,
            'next_run_at': task.next_run_at.isoformat() if task.next_run_at else None,
            'created_at': task.created_at.isoformat(),
            'updated_at': task.updated_at.isoformat(),
            'stats': stats,
            'latest_job': {
                'id': latest_job.id,
                'status': latest_job.status,
                'created_at': latest_job.created_at.isoformat(),
                'started_at': latest_job.started_at.isoformat() if latest_job.started_at else None,
                'finished_at': latest_job.finished_at.isoformat() if latest_job.finished_at else None,
                'duration_seconds': latest_job.duration_seconds,
                'error': latest_job.error,
                'output': latest_job.output,
            } if latest_job else None,
        }

        return JsonResponse(data)

    except Exception as e:
        logger.error(f"Failed to fetch task detail for task_id={task_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_task_jobs(request, task_id):
    """GET /admin/api/sqlery/tasks/<task_id>/jobs/?page=1&limit=20&status=failed

    Get paginated job history for a specific task.

    Args:
        task_id: Primary key of the ScheduledTask

    Query Parameters:
        page (int): Page number (default: 1)
        limit (int): Jobs per page (default: 20, max: 100)
        status (str): Filter by status - queued, running, success, failed

    Returns:
        JSON with paginated job list
    """
    try:
        task = ScheduledTask.objects.get(id=task_id)
    except ScheduledTask.DoesNotExist:
        return JsonResponse({'error': 'Task not found'}, status=404)

    try:
        # Parse query parameters
        page = int(request.GET.get('page', 1))
        limit = min(int(request.GET.get('limit', 20)), 100)  # Cap at 100
        status_filter = request.GET.get('status')  # queued, running, success, failed

        # Query jobs
        jobs = task.all_jobs.order_by('-created_at', '-id')
        if status_filter:
            jobs = jobs.filter(status=status_filter)

        # Paginate
        paginator = Paginator(jobs, limit)
        page_obj = paginator.get_page(page)

        page_jobs = list(page_obj)
        worker_pids = JobAttempt.worker_pids_for(page_jobs)
        data = {
            'page': page,
            'total_pages': paginator.num_pages,
            'total_count': paginator.count,
            'jobs': [{
                'id': j.id,
                'status': j.status,
                'created_at': j.created_at.isoformat(),
                'scheduled_at': j.scheduled_at.isoformat() if j.scheduled_at else None,
                'started_at': j.started_at.isoformat() if j.started_at else None,
                'finished_at': j.finished_at.isoformat() if j.finished_at else None,
                'duration_seconds': j.duration_seconds,
                'retry_count': j.retry_count,
                'output': j.output,
                'error': j.error,
                'traceback': j.traceback,
                'worker_pid': worker_pids.get(j.id),
            } for j in page_jobs]
        }

        return JsonResponse(data)

    except ValueError as e:
        return JsonResponse({'error': f'Invalid query parameter: {e}'}, status=400)
    except Exception as e:
        logger.error(f"Failed to fetch jobs for task_id={task_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_task_action(request, task_id):
    """POST /admin/api/sqlery/tasks/<task_id>/action/

    Perform an action on a task.

    Args:
        task_id: Primary key of the ScheduledTask

    Request Body (JSON):
        {
            "action": "enqueue" | "enable" | "disable"
        }

    Returns:
        JSON with success status and job_id (for enqueue action)
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        task = ScheduledTask.objects.get(id=task_id)
    except ScheduledTask.DoesNotExist:
        return JsonResponse({'error': 'Task not found'}, status=404)

    try:
        # Parse request body
        body = json.loads(request.body)
        action = body.get('action')

        if action == 'enqueue':
            # Enqueue task immediately - allow multiple jobs
            # from .utils import enqueue_task  # moved to top-level
            job = enqueue_task(task)
            return JsonResponse({'success': True, 'job_id': job.id})

        elif action == 'enable':
            # Enable task
            task.enabled = True
            task.save(update_fields=['enabled', 'updated_at'])
            return JsonResponse({'success': True})

        elif action == 'disable':
            # Disable task
            task.enabled = False
            task.save(update_fields=['enabled', 'updated_at'])
            return JsonResponse({'success': True})

        elif action == 'delete':
            # Delete task - only if disabled
            if task.enabled:
                return JsonResponse({
                    'error': 'Cannot delete an enabled task. Disable it first.',
                }, status=400)
            task_name = task.name
            task.delete()
            return JsonResponse({'success': True, 'deleted': task_name})

        else:
            return JsonResponse({
                'error': f'Invalid action: {action}',
                'valid_actions': ['enqueue', 'enable', 'disable', 'delete']
            }, status=400)

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON in request body'}, status=400)
    except Exception as e:
        logger.error(f"Failed to perform action on task_id={task_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_stop_job(request, job_id):
    """POST /admin/api/sqlery/jobs/<job_id>/stop/

    Stop a running job by killing its worker process.

    Returns:
        JSON with success status
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    job = QueuedJob.objects.filter(id=job_id).first()
    if job is None:
        return _job_gone_response(job_id, 'running')
    job.show_running(job.open_attempt())  # running = a queued row with an open attempt

    if job.status != 'running':
        return JsonResponse({'error': f'Job is not running (status: {job.status})'}, status=400)

    try:
        # import os  # moved to top-level
        # import signal  # moved to top-level

        # # Old: found worker and killed worker_pid (which is the parent).
        # # This killed the parent worker, not the forked child.
        # from .models import Worker
        # worker = Worker.objects.filter(current_job=job, status='busy').first()
        #
        # killed = False
        # if job.worker_pid:
        #     try:
        #         os.kill(job.worker_pid, signal.SIGTERM)
        #         killed = True
        #     except OSError:
        #         pass
        # elif worker and worker.pid:
        #     try:
        #         os.kill(worker.pid, signal.SIGTERM)
        #         killed = True
        #     except OSError:
        #         pass
        #
        # job.mark_failed(
        #     error="Stopped by admin user",
        #     termination_reason="stopped_by_user",
        # )
        #
        # if worker:
        #     worker.status = 'idle'
        #     worker.current_job = None
        #     worker.save(update_fields=['status', 'current_job', 'last_heartbeat'])

        killed = False
        # Kill the forked child (not the parent worker). PIDs come from the open execution
        # attempt (legacy job-row columns for pre-attempt jobs).
        worker_pid, child_pid = JobAttempt.process_ids(job)
        if child_pid:
            try:
                os.killpg(os.getpgid(child_pid), signal.SIGTERM)
                killed = True
            except (OSError, ProcessLookupError):
                try:
                    os.kill(child_pid, signal.SIGTERM)
                    killed = True
                except OSError:
                    pass
        elif worker_pid:
            # Legacy fallback for jobs without child_pid
            try:
                os.kill(worker_pid, signal.SIGTERM)
                killed = True
            except OSError:
                pass

        # Mark job as failed
        job.mark_failed(
            error="Stopped by admin user",
            termination_reason="stopped_by_user",
        )

        # Don't touch worker status — the parent is still alive and will
        # update its own state after detecting the child's exit via waitpid.

        return JsonResponse({
            'success': True,
            'killed': killed,
            'job_id': job.id,
        })

    except Exception as e:
        logger.error(f"Failed to stop job {job_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_worker_action(request, worker_id):
    """POST /admin/api/sqlery/workers/<worker_id>/action/

    Actions: pause, unpause, pause_for (with seconds param).
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    # from .models import Worker  # moved to top-level
    # import uuid as uuid_mod  # moved to top-level

    try:
        worker = Worker.objects.get(id=uuid.UUID(worker_id))
    except (ValueError, Worker.DoesNotExist):
        return JsonResponse({'error': 'Worker not found'}, status=404)

    try:
        body = json.loads(request.body)
        action = body.get('action')

        if action == 'pause':
            # Pause indefinitely (far future)
            worker.paused_until = timezone.now() + timedelta(days=365)
            worker.save(update_fields=['paused_until'])
            return JsonResponse({'success': True, 'paused_until': worker.paused_until.isoformat()})

        elif action == 'unpause':
            worker.paused_until = None
            worker.save(update_fields=['paused_until'])
            return JsonResponse({'success': True})

        elif action == 'pause_for':
            seconds = int(body.get('seconds', 300))
            worker.paused_until = timezone.now() + timedelta(seconds=seconds)
            worker.save(update_fields=['paused_until'])
            return JsonResponse({'success': True, 'paused_until': worker.paused_until.isoformat()})

        elif action == 'restart':
            # Send SIGTERM to the worker process — the daemon will detect the dead PID
            # within DAEMON_CHECK_INTERVAL seconds and spawn a replacement automatically.
            # import os  # moved to top-level
            # import signal as _signal  # moved to top-level

            if not worker.pid:
                return JsonResponse({'error': 'Worker has no PID'}, status=400)

            sent = False
            try:
                os.kill(worker.pid, signal.SIGTERM)
                sent = True
            except ProcessLookupError:
                pass  # already gone — daemon will clean it up and spawn a new one
            except PermissionError:
                return JsonResponse({'error': f'No permission to signal PID {worker.pid}'}, status=403)

            # Mark dead immediately so the daemon replaces it on its next check
            worker.status = 'dead'
            worker.save(update_fields=['status'])

            return JsonResponse({
                'success': True,
                'signal_sent': sent,
                'pid': worker.pid,
                'msg': 'Worker will be replaced by the daemon within ~10 seconds.',
            })

        elif action == 'delete':
            # Only stale (non-beating) workers may be removed. Re-validate server-side —
            # never trust the client's notion of staleness.
            deletable = is_worker_deletable(
                worker.status,
                worker.last_heartbeat,
                timezone.now(),
                worker_delete_staleness_threshold_seconds(),
            )
            if not deletable:
                return JsonResponse(
                    {'error': 'Worker is still active (beating) and cannot be deleted'},
                    status=409,
                )
            worker.delete()
            return JsonResponse({'success': True, 'worker_id': worker_id})

        else:
            return JsonResponse({'error': f'Invalid action: {action}'}, status=400)

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Worker action failed for {worker_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_remove_queued_job(request, job_id):
    """POST /admin/api/sqlery/jobs/<job_id>/remove/

    Remove a queued job (delete it). Only works for queued status.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    job = QueuedJob.objects.filter(id=job_id).first()
    if job is None:
        return _job_gone_response(job_id, 'queued')
    job.show_running(job.open_attempt())  # running = a queued row with an open attempt

    if job.status != 'queued':
        return JsonResponse({'error': f'Job is not queued (status: {job.status})'}, status=400)

    job.delete()
    return JsonResponse({'success': True, 'job_id': job_id})


@staff_required_json
def api_enqueue_job_now(request, job_id):
    """POST /admin/api/sqlery/jobs/<job_id>/enqueue-now/

    Clear scheduled_at on a queued job so it becomes immediately eligible for pickup.
    Only works for queued jobs with a future scheduled_at.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    job = QueuedJob.objects.filter(id=job_id).first()
    if job is None:
        return _job_gone_response(job_id, 'queued')
    job.show_running(job.open_attempt())  # running = a queued row with an open attempt

    if job.status != 'queued':
        return JsonResponse({'error': f'Job is not queued (status: {job.status})'}, status=400)

    if not job.scheduled_at or job.scheduled_at <= timezone.now():
        return JsonResponse({'error': 'Job is not scheduled for the future'}, status=400)

    job.scheduled_at = None
    job.save(update_fields=['scheduled_at'])
    return JsonResponse({'success': True, 'job_id': job.id})


@staff_required_json
def api_worker_detail(request, worker_id):
    """GET /admin/api/sqlery/workers/<worker_id>/

    Get detailed worker info including current job and recent job history.
    """
    # from .models import Worker  # moved to top-level
    # import uuid as uuid_mod  # moved to top-level

    try:
        worker_uuid = uuid.UUID(worker_id)
        # Old: Worker.objects.select_related('current_job', 'current_job__scheduled_task').get(...)
        # current_job FK demoted to current_job_id (D4, Phase 15)
        worker = Worker.objects.get(id=worker_uuid)
    except (ValueError, Worker.DoesNotExist):
        return JsonResponse({'error': 'Worker not found'}, status=404)

    now = timezone.now()

    # Current job
    current_job = None
    # Old: if worker.current_job:  (FK demoted — use current_job_id)
    if worker.current_job_id:
        try:
            j = QueuedJob.objects.select_related('scheduled_task').get(id=worker.current_job_id)
        except QueuedJob.DoesNotExist:
            j = None
        if j:
            elapsed = (now - j.started_at).total_seconds() if j.started_at else None
            current_job = {
                'id': j.id,
                'task_path': j.task_path,
                'task_name': _job_display_name(j),
                'status': j.status,
                'queue_name': j.queue_name,
                'started_at': j.started_at.isoformat() if j.started_at else None,
                'elapsed_seconds': elapsed,
            }

    # Job history — query by worker FK (persisted after completion)
    # (finished jobs are in history, which keeps the worker column)
    recent_jobs = JobHistory.objects.filter(worker_id=worker.pk).order_by('-finished_at')[:50]

    jobs_history = [{
        'id': j.id,
        'task_path': j.task_path,
        'task_name': _job_display_name(j),
        'status': j.status,
        'queue_name': j.queue_name,
        'created_at': j.created_at.isoformat(),
        'started_at': j.started_at.isoformat() if j.started_at else None,
        'finished_at': j.finished_at.isoformat() if j.finished_at else None,
        'duration_seconds': j.duration_seconds,
        'error': j.error,
    } for j in recent_jobs]

    # Upcoming (queued) jobs for this worker's queues
    worker_queues = worker.queues or []
    # from django.utils import timezone as _tz  # moved to top-level
    _now = timezone.now()
    if worker_queues:
        upcoming_qs = QueuedJob.objects.waiting().filter(
            queue_name__in=worker_queues
        ).filter(Q(scheduled_at__isnull=True) | Q(scheduled_at__lte=_now))
    else:
        upcoming_qs = QueuedJob.objects.waiting().filter(
            Q(scheduled_at__isnull=True) | Q(scheduled_at__lte=_now)
        )
    upcoming_jobs = [{
        'id': j.id,
        'task_path': j.task_path,
        'task_name': _job_display_name(j),
        'queue_name': j.queue_name,
        'priority': j.priority,
        'created_at': j.created_at.isoformat(),
        'scheduled_at': j.scheduled_at.isoformat() if j.scheduled_at else None,
    } for j in upcoming_qs.select_related('scheduled_task').order_by('-priority', 'created_at')[:20]]

    # Stats — use worker FK to find all jobs this worker has processed
    # from django.db.models import Avg  # moved to top-level
    worker_jobs_qs = JobAll.objects.filter(worker_id=worker.pk).order_by()
    job_stats = worker_jobs_qs.aggregate(
        total=Count('id'),
        success=Count('id', filter=Q(status='success')),
        failed=Count('id', filter=Q(status='failed')),
        avg_duration=Avg('duration_seconds', filter=Q(duration_seconds__isnull=False)),
    )

    heartbeat_age = (now - worker.last_heartbeat).total_seconds() if worker.last_heartbeat else None

    data = {
        'id': str(worker.id),
        'node_id': worker.node_id,
        'pid': worker.pid,
        'status': worker.status,
        'queues': worker.queues,
        'started_at': worker.started_at.isoformat() if worker.started_at else None,
        'last_heartbeat': worker.last_heartbeat.isoformat() if worker.last_heartbeat else None,
        'heartbeat_age': heartbeat_age,
        'paused_until': worker.paused_until.isoformat() if worker.paused_until else None,
        'is_paused': bool(worker.paused_until and worker.paused_until > now),
        'jobs_processed': worker.jobs_processed,
        'current_job': current_job,
        'upcoming_jobs': upcoming_jobs,
        'job_stats': job_stats,
        'jobs_history': jobs_history,
    }

    return JsonResponse(data)


@staff_required_json
def api_job_priority(request, job_id):
    """POST /admin/api/sqlery/jobs/<job_id>/priority/

    Change priority of a queued job.

    Request Body (JSON):
        {"action": "bump_up" | "bump_down" | "move_top" | "move_bottom"}
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    job = QueuedJob.objects.filter(id=job_id).first()
    if job is None:
        return _job_gone_response(job_id, 'queued')
    job.show_running(job.open_attempt())  # running = a queued row with an open attempt

    if job.status != 'queued':
        return JsonResponse({'error': f'Job is not queued (status: {job.status})'}, status=400)

    try:
        body = json.loads(request.body)
        action = body.get('action')

        if action == 'bump_up':
            job.priority += 10
        elif action == 'bump_down':
            job.priority -= 10
        elif action == 'move_top':
            max_pri = QueuedJob.objects.waiting().filter(
                queue_name=job.queue_name,
            ).aggregate(m=Max('priority'))['m'] or 0
            job.priority = max_pri + 10
        elif action == 'move_bottom':
            min_pri = QueuedJob.objects.waiting().filter(
                queue_name=job.queue_name,
            ).aggregate(m=Min('priority'))['m'] or 0
            job.priority = min_pri - 10
        else:
            return JsonResponse({
                'error': f'Invalid action: {action}',
                'valid_actions': ['bump_up', 'bump_down', 'move_top', 'move_bottom'],
            }, status=400)

        job.save(update_fields=['priority'])
        return JsonResponse({'success': True, 'job_id': job.id, 'priority': job.priority, 'action': action})

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON in request body'}, status=400)
    except Exception as e:
        logger.error(f"Failed to change priority for job {job_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_queue_jobs(request, queue_name):
    """GET /admin/api/sqlery/queues/<queue_name>/jobs/

    Get jobs for a specific queue: queued, running, and recently finished (last 60s).
    """
    try:
        now = timezone.now()
        cutoff = now - timedelta(seconds=60)

        jobs = JobAll.objects.filter(queue_name=queue_name).filter(
            Q(status__in=['queued', 'running']) |
            Q(status__in=['success', 'failed'], finished_at__gte=cutoff)
        ).order_by(
            # running first, then queued, then finished
            '-status',  # running > queued > success > failed (alphabetically desc)
            '-created_at',
        )[:50]

        jobs = list(jobs)
        worker_pids = JobAttempt.worker_pids_for(jobs)
        data = [{
            'id': j.id,
            'status': j.status,
            'task_path': j.task_path,
            'task_name': _job_display_name(j),
            'created_at': j.created_at.isoformat(),
            'started_at': j.started_at.isoformat() if j.started_at else None,
            'finished_at': j.finished_at.isoformat() if j.finished_at else None,
            'duration_seconds': j.duration_seconds,
            'error': j.error,
            'worker_pid': worker_pids.get(j.id),
        } for j in jobs]

        return JsonResponse({'jobs': data, 'queue_name': queue_name})

    except Exception as e:
        logger.error(f"Failed to fetch queue jobs for {queue_name}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_queue_health(request):
    """GET /admin/api/sqlery/queue-health/

    Average and maximum queue wait of the last 24 hours, per task with priority above 0 (#73).
    """
    try:
        return JsonResponse(get_queue_health())
    except Exception as e:
        logger.error(f"Failed to compute queue health: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_engine(request):
    """GET /admin/api/sqlery/engine/

    The native worker engine: which worker runs which engine and version, the open alarms and
    those of the last 24 hours (#97). A monitor may poll it.
    """
    try:
        return JsonResponse(engine_watch.watch.report())
    except Exception as e:
        logger.error(f"Failed to read the alarms of the native engine: {e}")
        return JsonResponse({'error': 'The alarms cannot be read; see the log'}, status=500)


@staff_required_json
def api_engine_reset(request):
    """POST /admin/api/sqlery/engine/reset/ with ``{"node": "<name>"}`` or, for all, ``{}``.

    Lets the workers of the node use the native engine again after it was switched off.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    try:
        body = json.loads(request.body or '{}')
        node = body.get('node')
        if node is not None and not isinstance(node, str):
            raise ValueError
    except (ValueError, AttributeError):
        return JsonResponse({'error': 'Invalid request body'}, status=400)
    try:
        nodes = engine_watch.reset(node, by=f"reset by {request.user.get_username()}")
    except Exception as e:
        logger.error(f"Failed to reset the native engine: {e}")
        return JsonResponse({'error': 'The reset failed; see the log'}, status=500)
    return JsonResponse({'success': True, 'nodes': nodes})


@staff_required_json
def api_activity_feed(request):
    """GET /admin/api/sqlery/feed/?since=<iso>&limit=100

    Returns recent job events (queued, started, finished, failed) derived
    from job timestamps.  Events are sorted newest-first.

    Query Parameters:
        since (str): ISO datetime — only return events after this time.
                     Defaults to 5 minutes ago.
        limit (int): Max events to return (default 100, max 500).
    """
    try:
        now = timezone.now()
        since_str = request.GET.get('since')
        if since_str:
            # from datetime import datetime as dt  # moved to top-level
            since = datetime.fromisoformat(since_str)
            if since.tzinfo is None:
                # from datetime import timezone as _tz  # moved to top-level
                since = since.replace(tzinfo=dt_timezone.utc)
        else:
            since = now - timedelta(minutes=5)

        limit = min(int(request.GET.get('limit', 100)), 500)

        # Fetch jobs that had any activity since the cutoff
        # A finished job had its last activity when it finished, so history is read by
        # finish time (which prunes its partitions); live jobs by any of their timestamps.
        live = QueuedJob.objects.filter(
            Q(created_at__gte=since) |
            Q(started_at__gte=since) |
            Q(finished_at__gte=since)
        ).order_by('-created_at')[:limit]
        finished = JobHistory.objects.filter(finished_at__gte=since).order_by('-created_at')[:limit]
        jobs = sorted([*live, *finished], key=lambda j: j.created_at, reverse=True)[:limit]

        events = []
        for j in jobs:
            name = _job_display_name(j)
            queue = j.queue_name

            # Queued event
            if j.created_at and j.created_at >= since:
                events.append({
                    'job_id': j.id,
                    'type': 'queued',
                    'msg': f'{name} queued on {queue}',
                    'name': name,
                    'queue': queue,
                    'time': j.created_at.isoformat(),
                })

            # Started event
            if j.started_at and j.started_at >= since:
                events.append({
                    'job_id': j.id,
                    'type': 'started',
                    'msg': f'{name} started on {queue}',
                    'name': name,
                    'queue': queue,
                    'time': j.started_at.isoformat(),
                })

            # Finished event
            if j.finished_at and j.finished_at >= since and j.status == 'success':
                dur = f' ({j.duration_seconds:.1f}s)' if j.duration_seconds else ''
                events.append({
                    'job_id': j.id,
                    'type': 'success',
                    'msg': f'{name} finished successfully{dur}',
                    'name': name,
                    'queue': queue,
                    'time': j.finished_at.isoformat(),
                })

            # Failed event
            if j.finished_at and j.finished_at >= since and j.status == 'failed':
                err = ''
                if j.error:
                    err = f' — {j.error[:80]}'
                # Include task_path as subtitle so the feed always shows what failed
                task_path_hint = j.task_path if j.task_path and j.task_path != name else None
                events.append({
                    'job_id': j.id,
                    'type': 'failed',
                    'msg': f'{name} failed{err}',
                    'name': name,
                    'subtitle': task_path_hint,
                    'queue': queue,
                    'error': j.error,
                    'time': j.finished_at.isoformat(),
                })

        # --- Health warnings (synthetic events, always at "now") ---
        # health_events = _compute_health_warnings(now)
        health_events = _get_health_warnings(now)
        events.extend(health_events)

        # Sort newest first
        events.sort(key=lambda e: e['time'], reverse=True)
        events = events[:limit]

        return JsonResponse({'events': events, 'since': since.isoformat()})

    except Exception as e:
        logger.error(f"Activity feed failed: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_clear_jobs(request):
    """POST /admin/api/sqlery/jobs/clear/

    Clear completed jobs by status.

    Request Body (JSON):
        {"status": "failed"}  or  {"status": "success"}

    Returns:
        JSON with count of deleted jobs
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        body = json.loads(request.body)
        status = body.get('status')

        if status not in ('failed', 'success', 'archived'):
            return JsonResponse({'error': 'status must be "failed", "success", or "archived"'}, status=400)

        # Finished jobs are in history, which retention (and this) alone removes.
        from .cleanup import _delete_history

        deleted_count = _delete_history(JobHistory.objects.filter(status=status))
        return JsonResponse({'success': True, 'deleted': deleted_count, 'status': status})

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Clear jobs failed: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_archive_scheduled_jobs(request):
    """POST /admin/api/sqlery/jobs/archive-scheduled/

    Archive one or more scheduled (future-dated) queued jobs by setting
    their status to 'archived'.

    Request Body (JSON):
        {"job_ids": [1, 2, 3]}

    Returns:
        JSON with count of archived jobs
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        body = json.loads(request.body)
        job_ids = body.get('job_ids', [])

        if not job_ids:
            return JsonResponse({'error': 'job_ids is required and must be non-empty'}, status=400)

        from . import ready
        from .db_compat import write_atomic

        with write_atomic():
            queued = QueuedJob.objects.waiting().filter(id__in=job_ids)
            archived_ids = list(queued.values_list('id', flat=True))
            ready.remove(archived_ids)  # archived jobs are no longer claimable (entries first)
            updated = queued.update(status='archived')

        return JsonResponse({'success': True, 'archived': updated})

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Archive scheduled jobs failed: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_vacuum(request):
    """POST /admin/api/sqlery/vacuum/

    Run database vacuum and cleanup. Useful after bulk deletes.

    Returns:
        JSON with vacuum results
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        # from ..compat import get_backend  # moved to top-level
        backend = get_backend()
        result = backend.vacuum_database()
        return JsonResponse({'success': True, 'result': result})
    except Exception as e:
        logger.error(f"Vacuum failed: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_manual_intervention(request):
    """POST /admin/api/sqlery/intervene/

    Trigger manual intervention via the daemon command queue.

    Creates a DaemonCommand(command='manual_intervention') and waits
    up to 15 seconds for the daemon to process it. If the daemon is
    alive, it will pick up the command on its next cycle (<=10s).

    If the daemon appears down, falls back to direct DB-only intervention.

    Returns:
        200: {"status": "completed", "result": {...}}
        202: {"status": "pending", "message": "..."}
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    # ── Gate: refuse to intervene if system is healthy ─────────
    #
    # diagnose_system_health() is a read-only check that returns a
    # list of detected problems. If empty, the system is working
    # correctly and intervention would only cause harm (killing
    # healthy workers, failing running jobs, etc.).
    #
    # check_os=False because this runs in the web server process,
    # which may be in a different container/PID namespace than the
    # workers. PID checks would be meaningless. DB-only checks
    # (stale heartbeats, ghost jobs, queue counts) are sufficient
    # to gate the request — the daemon will do the OS-level checks
    # when it processes the command.
    # from .intervention import diagnose_system_health  # moved to top-level
    problems = diagnose_system_health(check_os=False)
    if not problems:
        return JsonResponse({
            'status': 'rejected',
            'message': 'System appears healthy — no intervention needed',
            'checks_passed': [
                'All busy worker heartbeats are fresh (<120s)',
                'Daemon lease is not expired',
                'No ghost running jobs',
                'No queued jobs without workers',
                'No running jobs past their timeout',
            ],
        }, status=409)

    # Check if there's already a pending intervention
    existing = DaemonCommand.objects.filter(
        command='manual_intervention',
        status='pending',
    ).first()
    if existing:
        return JsonResponse({
            'status': 'pending',
            'message': 'Intervention already queued',
            'command_id': existing.id,
        }, status=202)

    # Create the command (include diagnosis so daemon doesn't re-check)
    cmd = DaemonCommand.objects.create(
        command='manual_intervention',
        payload={
            'triggered_by': 'dashboard',
            'triggered_at': timezone.now().isoformat(),
        },
    )

    # Wait for daemon to pick it up (up to 15 seconds, polling every 1s)
    for _ in range(15):
        time.sleep(1)
        cmd.refresh_from_db()
        if cmd.status in ('completed', 'failed'):
            return JsonResponse({
                'status': cmd.status,
                'result': cmd.result,
                'processed_at': cmd.processed_at.isoformat() if cmd.processed_at else None,
            })

    # Daemon didn't pick it up — check if it's alive via heartbeat file
    # from django.conf import settings as django_settings  # moved to top-level
    heartbeat_file = Path(django_settings.BASE_DIR) / 'tmp' / 'sqlery_daemon.heartbeat'
    daemon_alive = False
    if heartbeat_file.exists():
        try:
            ts = float(heartbeat_file.read_text().strip())
            daemon_alive = (time.time() - ts) < 60
        except (ValueError, OSError):
            pass

    if not daemon_alive:
        # Daemon is down — do a direct intervention (fallback)
        cmd.delete()
        # from .intervention import do_manual_intervention_direct  # moved to top-level
        result = do_manual_intervention_direct()
        return JsonResponse({
            'status': 'completed',
            'result': result,
            'note': 'Daemon appears down — intervention ran directly from API',
        })

    return JsonResponse({
        'status': 'pending',
        'message': 'Command queued but daemon has not processed it yet',
        'command_id': cmd.id,
    }, status=202)


def _serialize_django_job(job, now, *, include_detail=False):
    """Serialize a QueuedJob / JobHistory / JobAll row with full lifecycle timings."""
    created = getattr(job, 'created_at', None)
    scheduled = getattr(job, 'scheduled_at', None)
    started = getattr(job, 'started_at', None)
    finished = getattr(job, 'finished_at', None)
    status = getattr(job, 'status', 'unknown')

    is_scheduled = dash_contract.is_scheduled_for_future(status, scheduled, now)
    running_seconds = dash_contract.running_elapsed_seconds(status, started, now)
    duration_seconds = dash_contract.execution_duration_seconds(
        started, finished, getattr(job, 'duration_seconds', None)
    )
    queue_wait_seconds = dash_contract.queue_wait_seconds(status, created, scheduled, started, now)

    raw_error = getattr(job, 'error', None) or ''
    tags = getattr(job, 'tags', None)
    if not isinstance(tags, list):
        tags = []

    task_name = getattr(job, 'job_name', None) or None
    if not task_name:
        try:
            task_name = _job_display_name(job)
        except Exception:
            task_name = getattr(job, 'task_path', '')

    worker_id = getattr(job, 'worker_id', None)
    data = {
        'id': job.id,
        'job_name': getattr(job, 'job_name', None),
        'task_name': task_name,
        'task_path': getattr(job, 'task_path', ''),
        'queue_name': getattr(job, 'queue_name', 'default'),
        'status': status,
        'is_scheduled': is_scheduled,
        'priority': getattr(job, 'priority', 0),
        'worker_id': str(worker_id) if worker_id else None,
        'worker_pid': getattr(job, 'worker_pid', None),
        'child_pid': getattr(job, 'child_pid', None),
        'created_at': created.isoformat() if created else None,
        'scheduled_at': scheduled.isoformat() if scheduled else None,
        'started_at': started.isoformat() if started else None,
        'finished_at': finished.isoformat() if finished else None,
        'queue_wait_seconds': queue_wait_seconds,
        'running_seconds': running_seconds,
        'duration_seconds': duration_seconds,
        'error': dash_contract.error_preview(raw_error, include_detail),
        'termination_reason': getattr(job, 'termination_reason', None) or '',
        'retry_count': getattr(job, 'retry_count', 0) or 0,
        'max_retries': getattr(job, 'max_retries', 0) or 0,
        'parent_job_id': getattr(job, 'parent_job_id', None),
        'timeout_seconds': getattr(job, 'timeout_seconds', None),
        'tags': tags,
    }

    if include_detail:
        attempts_qs = JobAttempt.objects.filter(job_id=job.id).order_by('-claimed_at', '-id')[:50]
        attempts = []
        for a in attempts_qs:
            dur = None
            if a.claimed_at:
                end_t = a.finished_at or now
                dur = max(0.0, round((end_t - a.claimed_at).total_seconds(), 3))
            attempts.append({
                'id': a.id,
                'worker_id': str(a.worker_id) if a.worker_id else None,
                'worker_pid': a.worker_pid,
                'child_pid': a.child_pid,
                'node_id': getattr(a, 'node_id', None),
                'claimed_at': a.claimed_at.isoformat() if a.claimed_at else None,
                'finished_at': a.finished_at.isoformat() if a.finished_at else None,
                'outcome': a.outcome or 'running',
                'duration_seconds': dur,
            })

        data.update({
            'kwargs': getattr(job, 'kwargs', None) or {},
            'output': getattr(job, 'output', None) or '',
            'traceback': getattr(job, 'traceback', None) or '',
            'meta': getattr(job, 'meta', None) or {},
            'dependencies': getattr(job, 'dependencies', None) or [],
            'runs': getattr(job, 'runs', None) or [],
            'attempts': attempts,
            'retry_backoff': getattr(job, 'retry_backoff', None),
            'allow_parallel': getattr(job, 'allow_parallel', None),
            'ttl': getattr(job, 'ttl', None),
            'result_ttl': getattr(job, 'result_ttl', None),
            'failure_ttl': getattr(job, 'failure_ttl', None),
            'on_success_path': getattr(job, 'on_success_path', None) or '',
            'on_failure_path': getattr(job, 'on_failure_path', None) or '',
            'scheduled_task_id': getattr(job, 'scheduled_task_id', None),
        })
    return data


@staff_required_json
def api_jobs_explorer(request):
    """GET /admin/api/sqlery/jobs/

    Full-lifecycle paginated job explorer (all, queued, scheduled, running, success, failed, archived).
    """
    try:
        now = timezone.now()
        status = dash_contract.normalize_lifecycle_status(request.GET.get('status'))
        queue_name = (request.GET.get('queue') or '').strip()
        search = (request.GET.get('q') or '').strip()
        try:
            raw_limit = int(request.GET.get('limit', 25))
        except (TypeError, ValueError):
            raw_limit = 25
        try:
            raw_offset = int(request.GET.get('offset', 0))
        except (TypeError, ValueError):
            raw_offset = 0
        limit, offset = dash_contract.clamp_page_window(raw_limit, raw_offset)

        # Aggregated lifecycle counts (single fast GROUP BY + scheduled count)
        counts = {
            'all': 0,
            'queued': 0,
            'scheduled': 0,
            'running': 0,
            'success': 0,
            'failed': 0,
            'archived': 0,
        }
        for row in JobAll.objects.values('status').annotate(c=Count('id')):
            st = row['status']
            c = row['c']
            counts['all'] += c
            if st in counts:
                counts[st] = c
        counts['scheduled'] = QueuedJob.objects.filter(
            status='queued', scheduled_at__gt=now
        ).count()

        qs = JobAll.objects.all()
        if queue_name:
            qs = qs.filter(queue_name=queue_name)

        if status == 'scheduled':
            qs = qs.filter(status='queued', scheduled_at__gt=now).order_by('scheduled_at', '-priority', 'id')
        elif status == 'queued':
            qs = qs.filter(status='queued').filter(
                Q(scheduled_at__isnull=True) | Q(scheduled_at__lte=now)
            ).order_by('-priority', 'created_at', 'id')
        elif status in ('running', 'success', 'failed', 'archived'):
            qs = qs.filter(status=status).order_by('-created_at', '-id')
        else:
            qs = qs.order_by('-created_at', '-id')

        if search:
            q_filter = (
                Q(task_path__icontains=search)
                | Q(queue_name__icontains=search)
                | Q(error__icontains=search)
                | Q(job_name__icontains=search)
            )
            if search.isdigit():
                q_filter |= Q(id=int(search))
            qs = qs.filter(q_filter)

        total = qs.count()
        page_rows = list(qs[offset : offset + limit])
        items = [_serialize_django_job(j, now, include_detail=False) for j in page_rows]

        return JsonResponse({
            'items': items,
            'total': total,
            'counts': counts,
            'limit': limit,
            'offset': offset,
            'status': status,
            'queue': queue_name,
            'q': search,
        })
    except Exception as e:
        logger.error(f"Failed to fetch jobs explorer: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_job_detail(request, job_id):
    """GET /admin/api/sqlery/jobs/<job_id>/detail/

    Full job inspector payload (kwargs, output, error, traceback, attempts, timings).
    """
    try:
        now = timezone.now()
        job = QueuedJob.objects.filter(id=job_id).first()
        if job is not None:
            try:
                job.show_running(job.open_attempt())
            except Exception:
                pass
        else:
            job = JobHistory.objects.filter(id=job_id).first()

        if job is None:
            return JsonResponse({'error': 'Job not found'}, status=404)

        return JsonResponse(_serialize_django_job(job, now, include_detail=True))
    except Exception as e:
        logger.error(f"Failed to fetch job detail {job_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@staff_required_json
def api_retry_job(request, job_id):
    """POST /admin/api/sqlery/jobs/<job_id>/retry/

    Clone and re-enqueue a job immediately.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    try:
        job = QueuedJob.objects.filter(id=job_id).first() or JobHistory.objects.filter(id=job_id).first()
        if job is None:
            return JsonResponse({'error': 'Job not found'}, status=404)

        new_job = QueuedJob.objects.create(
            task_path=job.task_path,
            kwargs=getattr(job, 'kwargs', None) or {},
            queue_name=job.queue_name,
            priority=job.priority,
            status='queued',
            scheduled_at=None,
            max_retries=getattr(job, 'max_retries', 0) or 0,
            retry_backoff=getattr(job, 'retry_backoff', 1.0) or 1.0,
            allow_parallel=getattr(job, 'allow_parallel', False),
            timeout_seconds=getattr(job, 'timeout_seconds', None),
            tags=getattr(job, 'tags', None) or [],
            parent_job_id=job.id,
        )
        return JsonResponse({
            'success': True,
            'job_id': job_id,
            'new_job_id': new_job.id,
        })
    except Exception as e:
        logger.error(f"Failed to retry job {job_id}: {e}")
        return JsonResponse({'error': str(e)}, status=500)
