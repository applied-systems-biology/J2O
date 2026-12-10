from datetime import datetime
import json
import logging
import os
import re
import signal
import uuid
from typing import Optional
import traceback
import tempfile
import contextlib
import fnmatch
import io
import shutil
import mimetypes
from pathlib import Path
import zipfile
import io
from io import BytesIO

from JIPipePlugin import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_protect

from JIPipePlugin.celery import app
from J2O.tasks import run_jipipe_ephemeral, download_omero_input_task
from celery.result import AsyncResult

import omero
import omero.model
from omero.rtypes import rstring, rlong
from omeroweb.decorators import login_required
from omero.cli import CLI, NonZeroReturnCode
import omero.model as omodel
from omero.model import ProjectI

# Directory where JIPipe files are stored (customizable via Django settings)
LOG_DIR = settings.J2O_LOG_DIR
JIPIPE_TEMP_DIR = settings.J2O_TEMP_DIR

# Time (in seconds) to keep PIDs in cache before expiring (None == never expire)
CACHE_TIMEOUT: Optional[int] = None

# Time (in seconds) to keep input-download status entries in the shared cache before expiring
INPUT_DOWNLOAD_STATUS_TTL = 6 * 60 * 60

# Initialize the logger
logger = logging.getLogger(__name__)

@login_required()
def j2o_index(request, conn=None, **kwargs) -> HttpResponse:
    """
    Display the J2O HTML.

    URL: J2O/j2o_index/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    # GPU is available if a static GPU device is configured (GPU_DEVICES is non-empty).
    gpu_available = bool(settings.GPU_DEVICES.strip())
    return render(
        request,
        'J2O/dataset_input.html',
        {
            'gpu_available': gpu_available,
            # Expose debug flag so the frontend can gate verbose console output.
            'j2o_debug': getattr(settings, 'J2O_DEBUG', False),
        }
    )

@require_POST
@login_required()
def start_jipipe_job(request, conn=None, **kwargs) -> JsonResponse:
    """
    Start a JIPipe job in the background using Celery.
    Expects a JSON payload with jip_file_id - the JIPipe file content is fetched
    server-side from OMERO to avoid large request bodies.
    Returns JSON with the unique job ID of the started job.

    URL: J2O/start_jipipe_job/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """

    # Check for a live worker via inspect().ping()
    try:
        inspector = app.control.inspect(timeout=5)
        ping_response = inspector.ping() or {}

        # If no worker replies, don't start job
        if not ping_response:
            return JsonResponse({'error': 'Could not start job. No Celery workers are currently running.'}, status=503)

        # Parse the incoming configuration
        json_request = json.loads(request.body.decode('utf-8'))
        parameter_override_json = json_request.get('jip_parameter_overrides', {})
        user_directory_override_json = json_request.get('jip_user_directory_overrides', {})
        jip_file_name = json_request.get('jip_name', 'JIPipeProject.jip')
        major_version = json_request.get('major_version')
        temp_input = json_request.get('input_path')
        temp_output = json_request.get('output_path')
        jip_file_id = json_request.get('jip_file_id')
        requires_gpu = json_request.get('requires_gpu', False)
        override_DOM_elements_map = json_request.get('override_DOM_elements_map')
        uuid_to_project_id_map = json_request.get('uuid_to_project_id_map')
        run_metadata = json_request.get('run_metadata', {})

        # Server-side fetch of JIPipe file content from OMERO (avoids large request body)
        jip_file = conn.getObject('originalfile', jip_file_id)
        if jip_file is None:
            raise FileNotFoundError(f"JIPipe file with ID {jip_file_id} not found.")

        raw_bytes = b''.join(jip_file.getFileInChunks())
        if jip_file.getName().endswith('.jip'):
            jipipe_json = json.loads(raw_bytes.decode('utf-8'))
        elif jip_file.getName().endswith('.jipx'):
            # Reassemble the split JIPipe 6 project into a monolithic
            # JIPipe project dictionary.
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zip_ref:
                archive_files = set(zip_ref.namelist())

                if 'jipx.json' not in archive_files:
                    raise ValueError("No jipx.json manifest found in the .jipx archive.")

                manifest = json.loads(
                    zip_ref.read('jipx.json').decode('utf-8')
                )
                parts = manifest.get('parts')

                if not isinstance(parts, dict):
                    raise ValueError("Invalid .jipx manifest: 'parts' must be an object.")

                jipipe_json = {
                    'jipipe:project-type': 'project',
                    'jipipe:project-format-version':
                        manifest.get('format-version', 1),
                }

                # Each manifest entry maps an archive path to a .jip top-level key.
                for part_path, part_name in parts.items():
                    if not isinstance(part_path, str) or not isinstance(part_name, str):
                        raise ValueError(
                            "Invalid .jipx manifest: part paths and names must be strings."
                        )

                    if part_path not in archive_files:
                        raise ValueError(
                            f"Missing project part '{part_path}' in the .jipx archive."
                        )

                    jipipe_json[part_name] = json.loads(
                        zip_ref.read(part_path).decode('utf-8')
                    )
        elif jip_file.getName().endswith('.zip'):
            # Extract .jip from zip archive
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zip_ref:
                zip_contents = zip_ref.namelist()
                json_filename = None
                for file in zip_contents:
                    if file.endswith('.jip'):
                        json_filename = file
                        break
                if not json_filename:
                    raise FileNotFoundError("No .jip file found inside the zip archive.")
                with zip_ref.open(json_filename) as json_file:
                    jipipe_json = json.loads(json_file.read().decode('utf-8'))
        else:
            raise TypeError("Selected file is neither .jip nor .jipx nor .zip and is therefore not supported!")

        # For .zip files, also extract all other files to temp_input for the Celery task
        # (jipipe_json was already extracted above)
        if jip_file_name.endswith(".zip"):
            # Store the zip for debugging/reproducibility
            zip_path = os.path.join(temp_input, jip_file_name)
            with open(zip_path, "wb") as f:
                f.write(raw_bytes)

            # Extract everything into temp_input/<zip_root_contents...>
            with zipfile.ZipFile(BytesIO(raw_bytes)) as zf:
                for member in zf.infolist():
                    member_path = member.filename.replace("\\", "/")

                    # Skip weird entries (empty or root) and the .jip file (already processed)
                    if not member_path or member_path.endswith("/") and member_path.strip("/") == "":
                        continue
                    if member_path.endswith('.jip'):
                        continue  # Already extracted as jipipe_json

                    # Final path under temp_input
                    out_path = os.path.join(temp_input, member_path)

                    # Zip-slip protection: ensure extraction stays within temp_input
                    norm_root = os.path.abspath(temp_input)
                    norm_out = os.path.abspath(out_path)
                    if not (norm_out == norm_root or norm_out.startswith(norm_root + os.sep)):
                        raise ValueError(f"Unsafe path in zip entry: {member.filename}")

                    # Directory entry
                    if member.is_dir():
                        os.makedirs(out_path, exist_ok=True)
                        continue

                    # File entry
                    os.makedirs(os.path.dirname(out_path), exist_ok=True)
                    with zf.open(member) as src, open(out_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)

        # Prepare the log file path and unique job identifier to reference the job later on
        job_uuid = uuid.uuid4().hex
        start_time = datetime.now().strftime('%d-%m-%Y_%H:%M:%S')
        log_file = os.path.join(LOG_DIR, f'{start_time}_{jip_file_name}_{job_uuid}.log')
        
        # Create an empty log file immediately so it's available when the frontend tries to fetch it
        # The Celery worker will append to this file once it starts
        Path(log_file).touch()

        session_uuid = conn.c.getSessionId()
        host = conn.host
        port = int(conn.port)

        # Launch the background thread to run the JIPipe task using Celery and attach the unique job ID for reference
        owner = conn.getUser().getName()

        # Enrich the run metadata with the OMERO user name that started the workflow.
        # (Start time and execution duration are added by the Celery task itself.)
        if run_metadata is None:
            run_metadata = {}
        run_metadata.setdefault("OMERO user", owner)

        run_jipipe_ephemeral.apply_async(
            args=[session_uuid, host, port, jipipe_json, parameter_override_json, user_directory_override_json, job_uuid, owner, log_file, major_version, temp_input, temp_output, requires_gpu, override_DOM_elements_map, uuid_to_project_id_map, start_time, run_metadata],
            task_id=job_uuid,
            ignore_result=True,
        )

        # Collect job information to store in the cache
        job_info = {
        "job_uuid": job_uuid,
        "name": jip_file_name,
        "start_time": start_time,
        "log_file_path": log_file
        }

        # Update the cache to track active jobs for the user
        logger.info(f"Starting JIPipe job for user {owner} with job ID {job_uuid}")
        user_key = f"active_jipipe_jobs_{owner}"
        active = cache.get(user_key, [])
        active.append(job_info)
        cache.set(user_key, active, timeout=CACHE_TIMEOUT)

        return JsonResponse({'job_id': job_uuid, 'job_name': jip_file_name, 'job_start_time': start_time, 'log_file_path': log_file})
    
    except Exception as e:
        logger.exception("Exception while starting JIPipe job")
        return JsonResponse({'error': str(e), 'trace': traceback.format_exc()}, status=500)

@require_POST
@login_required()
def stop_jipipe_job(request, conn=None, **kwargs) -> JsonResponse:
    """
    Stop a running JIPipe job by revoking the Celery task.
    Expects a JSON payload containing the job_id to stop.
    Returns JSON with the status and job_id of the stopped 
    job if successful, or an error otherwise.

    URL: J2O/stop_jipipe_job/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        # Parse the incoming JSON payload to get the job_id
        job_dict = json.loads(request.body)
        job_uuid = job_dict.get('job_id')
        if not job_uuid:
            return JsonResponse({'error': 'No job ID was provided'}, status=422)
        
        # Get the current user and their active jobs from cache to verify ownership
        owner = conn.getUser().getName()
        user_key = f"active_jipipe_jobs_{owner}"
        active = cache.get(user_key, [])
        job_exists = any(job_info["job_uuid"] == job_uuid for job_info in active)
        if not job_exists:
            return JsonResponse({'error': f'Job does not exist for user {owner}'}, status=404)
        
        # Get active job infos
        active_job_info = [job_info for job_info in active if job_info["job_uuid"] == job_uuid][0]

        # Revoke the Celery task (terminate immediately with SIGTERM)
        result = AsyncResult(job_uuid)
        result.revoke(terminate=True, signal=signal.SIGTERM)

        # Remove the job from the active jobs cache after successful revoke
        active = [job for job in active if job["job_uuid"] != job_uuid]
        cache.set(user_key, active, timeout=CACHE_TIMEOUT)

        return JsonResponse({'status': 'terminated', 'job_uuid': job_uuid, 'name': active_job_info["name"], 'start_time': active_job_info["start_time"]})

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON', 'trace': traceback.format_exc()}, status=400)

@require_GET
@login_required()
def list_jipipe_jobs(request, conn=None, **kwargs):
    """
    List all active JIPipe jobs for the current user.
    Returns a JSON response with job IDs of currently 
    running jobs owned by the current user.
    
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """

    # Get the current user and their active jobs from cache
    owner = conn.getUser().getName()
    user_key = f"active_jipipe_jobs_{owner}"
    active = cache.get(user_key, [])
    return JsonResponse({'job_infos': active})

@require_GET
@login_required()
def get_latest_jipipe_job(request, conn=None, **kwargs):
    """
    Return the most recently started active JIPipe job for the current user.
    Returns a JSON response with the job UUID, name, start time, and the full
    list of active jobs. If no active jobs exist, all fields are returned as None.

    URL: J2O/get_latest_jipipe_job/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """

    try:
        # Get the current user and their active jobs from cache
        owner = conn.getUser().getName()
        user_key = f"active_jipipe_jobs_{owner}"
        active = cache.get(user_key, [])

        if not active:
            return JsonResponse({'job_uuid': None, 'name': None, 'start_time': None, 'active_list': None})

        # Get the infos for the latest job
        latest_job_time = 0.0
        latest_job_index = -1
        for job_index, job_info in enumerate(active):
            start_time_dt = datetime.strptime(job_info["start_time"], '%d-%m-%Y_%H:%M:%S')
            absolute_start_time = int(start_time_dt.timestamp())

            if absolute_start_time > latest_job_time:
                latest_job_time = absolute_start_time
                latest_job_index = job_index

        return JsonResponse({'job_uuid': active[latest_job_index]["job_uuid"],'name': active[latest_job_index]["name"], 'start_time': active[latest_job_index]["start_time"], 'active_list': active})
    
    except Exception as e:
        return JsonResponse({'error': str(e), 'trace': traceback.format_exc(), 'active_jobs': active}, status=500)

@require_GET
@login_required()
def fetch_jipipe_logs(request, job_uuid: str, conn=None, **kwargs) -> JsonResponse:
    """
    Fetch the logs for a specific JIPipe job using its UUID.
    Expects the job UUID as a URL parameter.
    Returns a JSON response with the job status and log lines.
    If the log is not found, returns a 400 error.

    URL: J2O/fetch_jipipe_logs/<str:job_uuid>/
    param request: Django HTTP request object
    param job_uuid: Unique identifier for the JIPipe job
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        # Get the log file from LOG_DIR using the job UUID
        log_file_path = None
        for file in os.listdir(LOG_DIR):
            if job_uuid in file:
                log_file_path = os.path.join(LOG_DIR, file)
        
        # Raise an error if the log file does not exist
        if not log_file_path:
            return JsonResponse({'error': f'Error retrieving jipipe log: Log file has not been created yet'}, status=400)

        # Get pagination parameters from query string
        # offset: starting line number (default: 0 = end of file for backward compatibility)
        # limit: max number of lines to return (default: 2000)
        # If offset is not provided, we return the last 'limit' lines (tail mode)
        offset = request.GET.get('offset', None)
        limit = int(request.GET.get('limit', 2000))
        
        # Read all log lines
        with open(log_file_path, 'r') as file_handle:
            all_log_lines = file_handle.read().splitlines()
        
        total_lines = len(all_log_lines)
        
        # Determine which lines to return
        if offset is not None:
            # Specific offset requested (forward pagination)
            offset = int(offset)
            log_lines = all_log_lines[offset:offset + limit]
        else:
            # No offset = return last 'limit' lines (tail mode - default for live streaming)
            log_lines = all_log_lines[-limit:] if total_lines > limit else all_log_lines
        
        # Check if the job is still active by looking in the cache
        owner = conn.getUser().getName()
        user_key = f"active_jipipe_jobs_{owner}"
        active = cache.get(user_key, [])
        active_job_uuid_list = [job["job_uuid"] for job in active]

        # Determine if the job finished by checking the exit code message or if it is still in the active set
        # Check the last lines of the FULL log file (not just the returned subset)
        # [J2O_ERROR] marker is written by tasks.py for errors that should be surfaced to the user
        error_line = next((line for line in all_log_lines if line.startswith("[J2O_ERROR]")), None)
        status = (
            'error' if error_line else
            'finished' if any("Clean-up finished" in line for line in all_log_lines[-10:]) else
            'canceled' if (job_uuid not in active_job_uuid_list) else
            'queued' if total_lines == 0 else
            'running'
        )

        # Check if canceled status is correct to prevent race condition
        if status == 'canceled':
            with open(log_file_path, 'r') as file_handle:
                all_log_lines = file_handle.read().splitlines()

                if any("Clean-up finished" in line for line in all_log_lines[-10:]):
                    status = 'finished'


        # Remove the job from active cache if it has finished but not removed yet
        if status != "running" and status != "queued" and job_uuid in active_job_uuid_list:
            active = [job for job in active if job["job_uuid"] != job_uuid]
            cache.set(user_key, active, timeout=CACHE_TIMEOUT)

        response_data = {
            'status': status,
            'logs': log_lines,
            'total_lines': total_lines,
            'returned_offset': total_lines - len(log_lines) if offset is None else offset
        }
        # Include the error message if status is 'error' so the frontend can display it
        if status == 'error' and error_line:
            response_data['error_message'] = error_line.replace("[J2O_ERROR] ", "", 1)
        return JsonResponse(response_data)
    
    except Exception as error:
        logger.exception('Failed to retrieve jipipe log: %s', error)
        return JsonResponse({'error': f'Error retrieving jipipe log: {error}'}, status=400)

@login_required()
def get_jipipe_config(request, jip_file_id: int, conn=None, **kwargs) -> JsonResponse:
    """
    Fetch the .jip file based on its file ID in OMERO.
    Expects the file ID as a URL parameter.
    Returns a JSON response with the parsed content of the .jip file.

    URL: J2O/get_jipipe_config/<jip_file_id>/
    param request: Django HTTP request object
    param jip_file_id: Unique identifier for the JIPipe file in OMERO
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        # Get the .jip file from OMERO using the provided file ID
        jip_file = conn.getObject('originalfile', jip_file_id)

        # If the file does not exist, return a 404 error
        if jip_file is None:
            raise FileNotFoundError(f".jip file with ID {jip_file_id} not found.")
        
        # Read and parse the JSON data from the annotation (file is either .jip, .jipx or .zip)
        raw_bytes = b''.join(jip_file.getFileInChunks())
        if jip_file.getName().endswith('.jip'):
            config_text = raw_bytes.decode('utf-8')
            config_data = json.loads(config_text)

        elif jip_file.getName().endswith('.jipx'):
            # JIPipe 6 stores the project parts as separate JSON files in the archive.
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zip_ref:
                archive_files = set(zip_ref.namelist())

                if 'jipx.json' not in archive_files:
                    raise ValueError("No jipx.json manifest found in the .jipx archive.")

                jipx_manifest = json.loads(
                    zip_ref.read('jipx.json').decode('utf-8')
                )
                parts = jipx_manifest.get('parts')

                if not isinstance(parts, dict):
                    raise ValueError("Invalid .jipx manifest: 'parts' must be an object.")

                # Recreate the header used by a monolithic .jip project.
                config_data = {
                    'jipipe:project-type': 'project',
                    'jipipe:project-format-version':
                        jipx_manifest.get('format-version', 1),
                }

                # The manifest maps each archive path to its .jip top-level key.
                for part_path, part_name in parts.items():
                    if not isinstance(part_path, str) or not isinstance(part_name, str):
                        raise ValueError("Invalid .jipx manifest: part paths and names must be strings.")

                    if part_path not in archive_files:
                        raise ValueError(
                            f"Missing project part '{part_path}' in the .jipx archive."
                        )

                    config_data[part_name] = json.loads(
                        zip_ref.read(part_path).decode('utf-8')
                    )

        elif jip_file.getName().endswith('.zip'):
            # Open the zip file in memory using a BytesIO object
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zip_ref:
                # List files inside the zip to find the .jip file
                zip_contents = zip_ref.namelist()
                json_filename = None
                
                # Find the first .jip file (assuming only one exists)
                for file in zip_contents:
                    if file.endswith('.jip'):
                        json_filename = file
                        break
                
                if not json_filename:
                    raise FileNotFoundError("No .jip file found inside the zip archive.")
                
                # Extract the JSON file content
                with zip_ref.open(json_filename) as json_file:
                    config_text = json_file.read().decode('utf-8')
                    config_data = json.loads(config_text)
        else:
            raise TypeError("Selected file is neither .jip nor .jipx nor .zip and is therefore not supported!")

    
    except FileNotFoundError as e:
        logger.error(str(e), exc_info=1)
        return JsonResponse({'error': str(e), 'trace': traceback.format_exc()}, status=404)
    
    except json.JSONDecodeError as parse_error:
        logger.error('Failed to parse JIPipe JSON: %s', parse_error)
        return JsonResponse({'error': str(parse_error), 'trace': traceback.format_exc()}, status=400)
    
    except TypeError as e:
        logger.error(str(e), exc_info=1)
        return JsonResponse({'error': str(e), 'trace': traceback.format_exc()}, status=422)

    except (zipfile.BadZipFile, ValueError) as e:
        logger.error(str(e), exc_info=True)
        return JsonResponse({'error': str(e), 'trace': traceback.format_exc()}, status=400)

    return JsonResponse(config_data, safe=False)

@login_required()
def list_jipipe_files(request, conn=None, **kwargs) -> JsonResponse:
    """
    List all unique JIPipe-related files attached to projects in 
    all OMERO groups of the current user. 
    Returns a JSON response with file IDs and names.

    URL: J2O/list_jipipe_files/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        original_group_id = conn.SERVICE_OPTS.getOmeroGroup()
        user_id = conn.getUserId()
        user_groups = list(conn.getOtherGroups(user_id))

        # Keep track of which file IDs we’ve already seen
        seen_file_ids = set()

        # Prepare a Python list to hold {fileID:…, fileName:…} dicts for .jip annotations
        all_jip_annotations = []

        # 3) Loop through each group, switch the service‐opts, and fetch every FileAnnotation
        for group in user_groups:
            # Set the session’s “active group” to gid
            conn.SERVICE_OPTS.setOmeroGroup(group.id)

            # Retrieve all FileAnnotation objects visible in this group
            # (returns a list of OMERO‐wrappers for FileAnnotation)
            file_annotations = conn.getObjects("FileAnnotation")
            for file_annotation in file_annotations:

                # Extract the numeric ID and the original filename
                file_id = file_annotation.getFile().getId()

                # Skip if we've already added this file_id
                if file_id in seen_file_ids:
                    continue
                seen_file_ids.add(file_id)

                # The FileAnnotation wrapper has a .getFile() method returning a FileI
                file_name = file_annotation.getFile().getName()

                # Only add .jip (legacy JIPipe), .jipx (starting from JIPipe 6) and .zip (RO-Crate format) files
                if file_name.endswith(".jip") or file_name.endswith(".jipx") or file_name.endswith(".zip"):
                    all_jip_annotations.append({
                        'file_id': file_id,
                        'file_name': file_name
                })

        return JsonResponse({'files': all_jip_annotations})
    
    except Exception as e:
        # log the full stack trace so you can see what went wrong
        logger.exception('Failed to list JIPipe files: {e}')
        return JsonResponse(
            {'error': f'Internal server error retrieving JIPipe files: {e}', 'trace': traceback.format_exc()}, status=500)
    
    finally:
        conn.SERVICE_OPTS.setOmeroGroup(original_group_id)

@login_required()
def list_available_datasets(request, conn=None, **kwargs) -> JsonResponse:
    """
    Lists all datasets associated with projects in 
    all OMERO groups of the current user. 
    Returns a JSON response with dataset_id and dataset_name.

    URL: J2O/list_available_datasets/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        original_group_id = conn.SERVICE_OPTS.getOmeroGroup()
        user_id = conn.getUserId()
        user_groups = list(conn.getOtherGroups(user_id))

        # Keep track of which file IDs we’ve already seen
        seen_dataset_ids = set()

        # Prepare a Python list to hold {fileID:…, fileName:…} dicts for .jip annotations
        all_available_datasets = []

        # 3) Loop through each group, switch the service‐opts, and fetch every Dataset
        for group in user_groups:
            # Set the session’s “active group” to gid
            conn.SERVICE_OPTS.setOmeroGroup(group.id)

            # Retrieve all Dataset objects visible in this group
            # (returns a list of OMERO‐wrappers for Dataset)
            datasets = conn.getObjects("Dataset")
            for dataset in datasets:

                # Extract the numeric ID and the original filename
                dataset_id = dataset.getId()

                # Skip if we've already added this file_id
                if dataset_id in seen_dataset_ids:
                    continue
                seen_dataset_ids.add(dataset_id)

                # The Dataset wrapper has a .getName() method returning dataset name
                dataset_name = dataset.getName()
                all_available_datasets.append({
                    'dataset_id': dataset_id,
                    'dataset_name': dataset_name
                })

        return JsonResponse({'available_datasets': all_available_datasets})
    
    except Exception as e:
        # log the full stack trace so you can see what went wrong
        logger.exception("Error when trying to lists available datasets: {e}", exc_info=1)
        return JsonResponse({'error': f'Internal server error listing available datasets: {e}', 'trace': traceback.format_exc()}, status=500)
    
    finally:
        conn.SERVICE_OPTS.setOmeroGroup(original_group_id)

@login_required()
def list_available_files(request, conn=None, **kwargs) -> JsonResponse:
    """
    Lists all files associated with projects in 
    all OMERO groups of the current user. 
    Returns a JSON response with file_id and file_name.

    URL: J2O/list_available_files/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        original_group_id = conn.SERVICE_OPTS.getOmeroGroup()
        user_id = conn.getUserId()
        user_groups = list(conn.getOtherGroups(user_id))

        # Keep track of which file IDs we’ve already seen
        seen_file_ids = set()

        # Prepare a Python list to hold {fileID:…, fileName:…} dicts for .jip annotations
        all_available_files = []

        # 3) Loop through each group, switch the service‐opts, and fetch every FileAnnotation
        for group in user_groups:
            # Set the session’s “active group” to gid
            conn.SERVICE_OPTS.setOmeroGroup(group.id)

            # Retrieve all FileAnnotation objects visible in this group
            # (returns a list of OMERO‐wrappers for FileAnnotation)
            annotations = conn.getObjects("FileAnnotation")
            for annotation in annotations:

                # Extract the numeric ID and the original filename
                file_obj = annotation.getFile()
                file_id = file_obj.getId()

                # Skip if we've already added this file_id
                if file_id in seen_file_ids:
                    continue
                seen_file_ids.add(file_id)

                # The FileAnnotation wrapper has a .getFile() method returning a FileI
                file_name = file_obj.getName()
                all_available_files.append({
                    'file_id': file_id,
                    'file_name': file_name
                })

        return JsonResponse({'available_files': all_available_files})
    
    except Exception as e:
        # log the full stack trace so you can see what went wrong
        logger.exception("Error when trying to lists available files: {e}", exc_info=1)
        return JsonResponse({'error': f'Internal server error listing available files: {e}', 'trace': traceback.format_exc()}, status=500)
    
    finally:
        conn.SERVICE_OPTS.setOmeroGroup(original_group_id)

@login_required()
def list_available_plates(request, conn=None, **kwargs) -> JsonResponse:
    """
    Lists all plates (from High Content Screens) in
    all OMERO groups of the current user.
    Returns a JSON response with plate_id, plate_name, and screen_name.

    URL: J2O/list_available_plates/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        original_group_id = conn.SERVICE_OPTS.getOmeroGroup()
        user_id = conn.getUserId()
        user_groups = list(conn.getOtherGroups(user_id))

        # Keep track of which plate IDs we've already seen
        seen_plate_ids = set()

        # Prepare a Python list to hold plate info dicts
        all_available_plates = []

        # Loop through each group, switch the service-opts, and fetch every Plate
        for group in user_groups:
            # Set the session's "active group" to gid
            conn.SERVICE_OPTS.setOmeroGroup(group.id)

            # Retrieve all Plate objects visible in this group
            plates = conn.getObjects("Plate")
            for plate in plates:

                # Extract the numeric ID
                plate_id = plate.getId()

                # Skip if we've already added this plate_id
                if plate_id in seen_plate_ids:
                    continue
                seen_plate_ids.add(plate_id)

                # Get plate name and parent screen name for context
                plate_name = plate.getName()
                screen_name = ""
                try:
                    parent = plate.getParent()
                    if parent is not None:
                        screen_name = parent.getName()
                except Exception:
                    pass

                all_available_plates.append({
                    'plate_id': plate_id,
                    'plate_name': plate_name,
                    'screen_name': screen_name
                })

        return JsonResponse({'available_plates': all_available_plates})

    except Exception as e:
        logger.exception("Error when trying to list available plates: {e}", exc_info=1)
        return JsonResponse({'error': f'Internal server error listing available plates: {e}', 'trace': traceback.format_exc()}, status=500)

    finally:
        conn.SERVICE_OPTS.setOmeroGroup(original_group_id)

@login_required()
def list_available_projects(request, conn=None, **kwargs) -> JsonResponse:
    """
    Lists all projects in all OMERO groups of the current user. 
    Returns a JSON response with project_id and project_name.

    URL: J2O/list_available_projects/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    try:
        original_group_id = conn.SERVICE_OPTS.getOmeroGroup()
        user_id = conn.getUserId()
        user_groups = list(conn.getOtherGroups(user_id))

        # Keep track of which file IDs we’ve already seen
        seen_project_ids = set()

        # Prepare a Python list to hold {fileID:…, fileName:…} dicts for .jip annotations
        all_available_projects = []

        # 3) Loop through each group, switch the service‐opts, and fetch every Project
        for group in user_groups:
            # Set the session’s “active group” to gid
            conn.SERVICE_OPTS.setOmeroGroup(group.id)

            # Retrieve all Project objects visible in this group
            # (returns a list of OMERO‐wrappers for Project)
            projects = conn.getObjects("Project")
            for project in projects:

                # Extract the numeric ID and the original filename
                project_id = project.getId()

                # Skip if we've already added this file_id
                if project_id in seen_project_ids:
                    continue
                seen_project_ids.add(project_id)

                # The Project wrapper has a .getName() method returning the project name
                project_name = project.getName()
                all_available_projects.append({
                    'project_id': project_id,
                    'project_name': project_name
                })

        return JsonResponse({'available_projects': all_available_projects})
    
    except Exception as e:
        # log the full stack trace so you can see what went wrong
        logger.exception("Failed to list available projects")
        return JsonResponse(
            {'error': f'Internal server error listing available projects: {e}'},
            status=500
        )
    
    finally:
        conn.SERVICE_OPTS.setOmeroGroup(original_group_id)


def create_temp_directories(request) -> JsonResponse:
    """
    Ensure LOG_DIR and JIPIPE_TEMP_DIR exist, then create unique temporary
    input and output directories inside JIPIPE_TEMP_DIR.
    Returns a JSON response with the paths to the created temp_input and
    temp_output directories, or an error if the configured directories cannot
    be created or written to.

    URL: J2O/create_temp_directories/
    param request: Django HTTP request object
    """

    # Check permissions early (optional but recommended)
    var_map = {"LOG_DIR": "omero.web.jipipe.logdir", "JIPIPE_TEMP_DIR": "omero.web.jipipe.tempdir"}
    error_string = ""
    for var in ["LOG_DIR", "JIPIPE_TEMP_DIR"]:
        try:
            path = Path(globals()[var])
            os.makedirs(path, exist_ok=True)
        except Exception as e:
            error_string += f"\nCannot create or write to directory '{path}' defined in {var_map[var]}: {e}"

    if len(error_string) > 0: 
        error_string += "\n\nConsult your system administrator to change permissions on the server or change the file location in the config!"
        return JsonResponse({'error': error_string}, status=500)

    # Create temporary directories for handling input and output
    temp_input = tempfile.mkdtemp(dir=JIPIPE_TEMP_DIR)
    temp_output = tempfile.mkdtemp(dir=JIPIPE_TEMP_DIR)

    return JsonResponse({'temp_input': temp_input, 'temp_output': temp_output})

@require_POST
def create_temp_subdirectories(request) -> JsonResponse:
    """
    Create a uniquely named subdirectory inside a parent temp directory.
    Expects a JSON body with 'parent_path' (the parent directory) and 'uuid'
    (the name of the subdirectory to create).
    Returns a JSON response with the path to the created subdirectory.

    URL: J2O/create_temp_subdirectories/
    param request: Django HTTP request object
    """

    # Get the uuid lists from the request
    json_request = json.loads(request.body.decode('utf-8'))
    parent_path = json_request.get('parent_path')
    uuid = json_request.get('uuid')

    # Create subdirectory
    sub_path = os.path.join(parent_path, uuid)
    os.makedirs(sub_path, exist_ok=True)

    return JsonResponse({'sub_path': sub_path}, status=201)

@require_POST
@csrf_protect
def remove_temp_directories(request):
    """
    Delete temp directories, but ONLY if they are within JIPIPE_TEMP_DIR.

    Expects JSON body: { "temp_directories": ["<path1>", "<path2>", ...] }

    Security:
    - only allows directories within JIPIPE_TEMP_DIR
    - refuses deleting JIPIPE_TEMP_DIR itself

    URL: J2O/remove_temp_directories/
    param request: Django HTTP request object
    """
    try:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except Exception:
            return JsonResponse({"error": "Invalid JSON payload"}, status=400)

        dirs = payload.get("temp_directories", [])
        if not isinstance(dirs, list):
            return JsonResponse({"error": "temp_directories must be a list"}, status=400)

        allowed_base = Path(JIPIPE_TEMP_DIR).resolve()
        if not allowed_base.exists() or not allowed_base.is_dir():
            return JsonResponse(
                {"error": "Server misconfiguration: JIPIPE_TEMP_DIR invalid"},
                status=400,
            )

        deleted, skipped, errors = [], [], []

        for raw in dirs:
            try:
                if raw is None or str(raw).strip() == "":
                    skipped.append({"path": raw, "reason": "empty path"})
                    continue

                requested = Path(str(raw))

                # If relative, interpret relative to allowed base
                if not requested.is_absolute():
                    requested = allowed_base / requested

                # Resolve to collapse '..' and symlinks
                requested = requested.resolve()

                # Ensure requested path is inside allowed_base
                try:
                    is_allowed = requested.is_relative_to(allowed_base)
                except AttributeError:
                    # Python < 3.9 fallback
                    is_allowed = (
                        str(requested).startswith(str(allowed_base) + os.sep)
                        or requested == allowed_base
                    )

                if not is_allowed:
                    skipped.append({"path": raw, "reason": "path not allowed"})
                    continue

                # Refuse deleting the base temp dir itself
                if requested == allowed_base:
                    skipped.append({"path": raw, "reason": "refusing to delete base temp dir"})
                    continue

                if requested.is_dir():
                    shutil.rmtree(str(requested))
                    deleted.append(str(requested))
                else:
                    skipped.append({"path": raw, "reason": "not a directory"})

            except Exception as e:
                logger.exception("Failed deleting temp directory %r", raw)
                errors.append({"path": raw, "error": str(e)})

        status = 207 if errors else 200
        return JsonResponse(
            {"deleted": deleted, "skipped": skipped, "errors": errors},
            status=status,
        )

    except Exception as e:
        logger.exception("remove_temp_directories unexpected failure: %s", e)
        return JsonResponse({"error": f"Unexpected error: {e}"}, status=400)

@require_POST
@login_required()
def get_temp_output_subdirectories(request, conn=None, **kwargs) -> JsonResponse:
    """
    Return immediate subdirectories of a given temp_output directory.

    Expects JSON body: { "temp_output": "<path>" }

    Security:
    - user must be logged in
    - only allows paths within JIPIPE_TEMP_DIR
    - lists only immediate subdirectories (no recursion)

    URL: J2O/get_temp_output_subdirectories/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional)
    """
    try:
        # Parse JSON body
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except Exception:
            return JsonResponse({"error": "Invalid JSON body"}, status=400)

        raw_path = payload.get("temp_output", "")
        if not raw_path:
            return JsonResponse({"error": "Missing required field: temp_output"}, status=400)

        allowed_base = Path(JIPIPE_TEMP_DIR).resolve()
        if not allowed_base.exists() or not allowed_base.is_dir():
            return JsonResponse({"error": "Server misconfiguration: JIPIPE_TEMP_DIR invalid"}, status=400)

        requested = Path(raw_path)

        # If temp_output is relative, interpret relative to allowed base
        if not requested.is_absolute():
            requested = allowed_base / requested

        # Resolve to remove '..' etc.
        requested = requested.resolve()

        # Ensure requested path is inside allowed_base
        try:
            is_allowed = requested.is_relative_to(allowed_base)
        except AttributeError:
            # Python < 3.9 fallback
            is_allowed = str(requested).startswith(str(allowed_base) + os.sep) or requested == allowed_base

        if not is_allowed:
            return JsonResponse({"error": "Path not allowed"}, status=403)

        if not requested.exists() or not requested.is_dir():
            return JsonResponse({"error": "Temp output directory not found"}, status=400)

        # List immediate subdirectories
        subdirs = []
        for name in os.listdir(str(requested)):
            full_path = requested / name
            if full_path.is_dir():
                subdirs.append(name)

        subdirs.sort()
        return JsonResponse({"subdirectories": subdirs})

    except Exception as error:
        logger.exception("Failed to list temp output subdirectories: %s", error)
        return JsonResponse({"error": f"Error retrieving temp output subdirectories: {error}"}, status=400)

# --------------- Helper functions for prefixed IDs and folder naming ---------------

def parse_prefixed_id(raw_id: str) -> tuple:
    """
    Parse a prefixed ID string like 'Dataset:123' or 'Plate:456'.
    Returns (type_str, numeric_id).
    Unprefixed numeric strings default to ('Dataset', int) for backward compatibility.

    param raw_id: Prefixed OMERO ID string (e.g. 'Dataset:123') or a bare numeric ID
    """
    raw_id = raw_id.strip()
    if ":" in raw_id:
        type_str, id_str = raw_id.split(":", 1)
        return (type_str, int(id_str))
    return ("Dataset", int(raw_id))  # backward compatibility


def well_to_name(row: int, column: int) -> str:
    """
    Convert zero-indexed OMERO well row/column to a well name.
    Row 0 -> A, Row 1 -> B, etc.
    Column 0 -> 1, Column 1 -> 2, etc. (no leading zero)
    Example: row=0, column=0 -> 'A1'

    param row: Zero-indexed well row (0 -> A, 1 -> B, ...)
    param column: Zero-indexed well column (0 -> 1, 1 -> 2, ...)
    """
    row_letter = chr(ord('A') + row)
    return f"{row_letter}{column + 1}"


def sanitize_name(name: str) -> str:
    """
    Sanitize an OMERO object name for use as a filesystem folder name.
    Replaces characters that are invalid in paths with underscores.

    param name: Raw OMERO object name (e.g. of a Dataset, Plate, or Project) to sanitize
    """
    return re.sub(r'[/\\:*?"<>|]', '_', name)


def _get_group_id(obj):
    """
    Extract the integer group ID from an OMERO gateway object's details.

    param obj: OMERO gateway wrapper object (e.g. Dataset, Plate, OriginalFile) whose details hold the group
    """
    g = obj.getDetails().group.id
    if hasattr(g, 'val'):
        return g.val
    if hasattr(g, 'getValue'):
        return g.getValue()
    return int(g)


def download_original_file_with_ctx(conn, obj, target_path, gid, chunk_size=1024 * 1024):
    """
    Download an OriginalFile using explicit OMERO group context via RawFileStore.

    This preserves the implicit session context and only adds/overrides
    omero.group, matching OMERO's own context-handling pattern.

    param conn: OMERO BlitzGateway connection used to access the RawFileStore
    param obj: OMERO gateway wrapper (or raw model object) of the OriginalFile to download
    param target_path: Absolute filesystem path where the file should be saved
    param gid: Integer OMERO group ID to set in the per-call Ice context
    param chunk_size: Size in bytes of each read chunk (default 1 MiB)
    """
    try:
        implicit_ctx = conn.c.ic.getImplicitContext()
        ctx = dict(implicit_ctx.getContext())
    except Exception:
        ctx = {}
    ctx["omero.group"] = str(gid)

    raw = obj._obj if hasattr(obj, "_obj") else obj

    file_id = raw.getId().getValue()
    size = raw.getSize().getValue()

    rfs = conn.c.sf.createRawFileStore()
    try:
        rfs.setFileId(file_id, _ctx=ctx)

        parent_dir = os.path.dirname(target_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        with open(target_path, "wb") as out:
            offset = 0
            while offset < size:
                length = min(chunk_size, size - offset)
                data = rfs.read(offset, length, _ctx=ctx)
                if not data:
                    break
                out.write(data)
                offset += len(data)
    finally:
        rfs.close()


def run_input_download(conn, out_dir, input_key, raw_ids):
    """
    Copy content of OMERO objects (Datasets, Plates, or OriginalFiles) to a temp
    directory on the server so they can be used as JIPipe workflow input.
    Returns the JsonResponse with the number of processed/saved files, the
    per-file save results, any errors, and the destination path(s).

    Called by download_omero_input_task (J2O.tasks) for background downloads
    queued by save_input_to_server, so that long downloads do not hit
    web-server/proxy/gateway timeouts (HTTP 504/500 after ~60s).

    param conn: OMERO BlitzGateway connection used to read the data
    param out_dir: Absolute path of the destination directory
    param input_key: Folder structure mode: 'folder-path', 'folder-paths',
                     'file-name', or 'file-names'
    param raw_ids: List of prefixed OMERO IDs (e.g. "Dataset:123")
    """
    try:
        # Parse prefixed IDs (e.g. "Dataset:123" -> ("Dataset", 123), "Plate:456" -> ("Plate", 456))
        # Unprefixed numeric IDs default to ("Dataset", id) for backward compatibility
        ids = [parse_prefixed_id(raw_id) for raw_id in raw_ids]

        if conn is None:
            return JsonResponse({'error': 'No OMERO connection'}, status=401)

        os.makedirs(out_dir, exist_ok=True)

        saved_files = 0
        processed_files = 0
        saves = []
        errors = []
        destination_path_s = []

        # Code for one folder structures (input are dataset or plate ids)
        if input_key == "folder-path":
            destination_path_s = out_dir
            for obj_type, obj_id in ids:

                if obj_type == "Dataset":
                    dataset = conn.getObject("Dataset", obj_id)
                    if dataset is None:
                        return JsonResponse({'error': f'Dataset {obj_id} not found'}, status=404)

                    dataset_group_id = _get_group_id(dataset)

                    for img in dataset.listChildren():
                        processed_files += 1
                        fileset = img.getFileset()
                        if fileset is None:
                            errors.append({'image_id': img.id, 'error': 'Image has no Fileset (no original files to save).'})
                            continue

                        # Mirror the CLI `omero download Image:<id> <dir>` behavior:
                        # keep the relative path under the Fileset's template prefix.
                        template_prefix = fileset.getTemplatePrefix() or ""

                        for ofile in fileset.listFiles():
                            try:
                                rel_dir = ofile.path.replace(template_prefix, "", 1)
                                target_dir = os.path.join(out_dir, rel_dir)
                                os.makedirs(target_dir, exist_ok=True)

                                target_path = os.path.join(target_dir, ofile.name)

                                if not os.path.exists(target_path):
                                    download_original_file_with_ctx(conn, ofile, target_path, dataset_group_id)
                                    saved_files += 1

                                saves.append({
                                    'image_id': img.id,
                                    'file_name': ofile.name,
                                    'saved_to': target_path
                                })

                            except Exception as e:
                                errors.append({
                                    'image_id': img.id,
                                    'file_name': getattr(ofile, 'name', None),
                                    'error': str(e)
                                })

                elif obj_type == "Plate":
                    original_group = conn.SERVICE_OPTS.getOmeroGroup()
                    plate_group_id = None
                    try:
                        conn.SERVICE_OPTS.setOmeroGroup(-1)  # Search across all groups
                        plate = conn.getObject("Plate", obj_id)
                        if plate is None:
                            return JsonResponse({'error': f'Plate {obj_id} not found'}, status=404)

                        plate_group_id = _get_group_id(plate)
                        conn.SERVICE_OPTS.setOmeroGroup(plate_group_id)

                        # Create plate folder with standardized naming: Plate_{Name}_{ID}
                        plate_name = sanitize_name(plate.getName())
                        plate_dir = os.path.join(out_dir, f"Plate_{plate_name}_{obj_id}")
                        os.makedirs(plate_dir, exist_ok=True)

                        # Build well mapping and collect unique Filesets.
                        # In HCS data, ALL images in a Plate share a single Fileset,
                        # so we must download it once and route files to well dirs
                        # based on the file naming pattern (e.g. "well-A2.ome.tiff" -> Well A2).
                        well_map = {}        # well_name -> {'dir': str, 'id': int, 'image_ids': [int]}
                        image_to_well = {}   # image_id  -> well_name
                        filesets = {}        # fileset_id -> fileset wrapper
                        fileset_images = {}  # fileset_id -> [image_id]

                        for well in plate.listChildren():
                            well_name = well_to_name(well.row, well.column)
                            # Create well folder with standardized naming: Well_{Row}{Column}_{ID}
                            well_dir = os.path.join(plate_dir, f"Well_{well_name}_{well.getId()}")
                            os.makedirs(well_dir, exist_ok=True)

                            image_ids = []
                            for well_sample in well.listChildren():
                                img = well_sample.getImage()
                                image_ids.append(img.id)
                                image_to_well[img.id] = well_name
                                processed_files += 1

                                fileset = img.getFileset()
                                if fileset is not None:
                                    if fileset.id not in filesets:
                                        filesets[fileset.id] = fileset
                                        fileset_images[fileset.id] = []
                                    fileset_images[fileset.id].append(img.id)
                                else:
                                    errors.append({'image_id': img.id, 'error': 'Image has no Fileset (no original files to save).'})

                            well_map[well_name] = {
                                'dir': well_dir,
                                'id': well.getId(),
                                'image_ids': image_ids,
                            }

                        # Download each unique Fileset once and route files to well directories
                        for fs_id, fileset in filesets.items():
                            template_prefix = fileset.getTemplatePrefix() or ""
                            is_shared = len(fileset_images[fs_id]) > 1

                            for ofile in fileset.listFiles():
                                try:
                                    file_name = ofile.name

                                    if is_shared:
                                        # Shared Fileset: route files to wells by file name pattern
                                        target_well_dir = None
                                        matched_well_name = None
                                        img_idx = 0  # default: first image in well

                                        # Parse well name and optional image index from file name.
                                        # Pattern: "well-A2.ome.tiff" -> well A2, image 0
                                        #          "well-C2-2.ome.tiff" -> well C2, image 1 (2nd image)
                                        well_match = re.match(
                                            r'well-([A-Z])(\d+)(?:-(\d+))?',
                                            file_name, re.IGNORECASE,
                                        )
                                        if well_match:
                                            row_letter = well_match.group(1).upper()
                                            col_num = int(well_match.group(2))  # strips leading zeros
                                            matched_well_name = f"{row_letter}{col_num}"
                                            if matched_well_name in well_map:
                                                target_well_dir = well_map[matched_well_name]['dir']
                                            # The "-N" suffix is 1-based; convert to 0-based index
                                            if well_match.group(3):
                                                img_idx = int(well_match.group(3)) - 1

                                        if target_well_dir is None:
                                            # Skip companion/metadata files that don't match the well pattern
                                            # These files (e.g., .ome.xml) are not needed for JIPipe processing
                                            continue

                                        img_id = None
                                        if matched_well_name and matched_well_name in well_map:
                                            img_ids = well_map[matched_well_name]['image_ids']
                                            if img_ids and img_idx < len(img_ids):
                                                img_id = img_ids[img_idx]
                                            elif img_ids:
                                                img_id = img_ids[0]
                                    else:
                                        # Non-shared Fileset: all files belong to one image's well
                                        img_id = fileset_images[fs_id][0]
                                        well_name = image_to_well.get(img_id)
                                        if well_name and well_name in well_map:
                                            target_well_dir = well_map[well_name]['dir']
                                        else:
                                            # Skip files that don't match any well
                                            continue

                                    # Save files directly to well directory with original filename
                                    target_path = os.path.join(target_well_dir, file_name)

                                    if not os.path.exists(target_path):
                                        download_original_file_with_ctx(conn, ofile, target_path, plate_group_id)
                                        saved_files += 1

                                    saves.append({
                                        'image_id': img_id,
                                        'file_name': file_name,
                                        'saved_to': target_path
                                    })

                                except Exception as e:
                                    errors.append({
                                        'file_name': getattr(ofile, 'name', None),
                                        'error': str(e)
                                    })
                    finally:
                        conn.SERVICE_OPTS.setOmeroGroup(original_group)

        # Code for multiple folders structures (input are dataset or plate ids)
        elif input_key == "folder-paths":
            for obj_type, obj_id in ids:

                if obj_type == "Dataset":
                    dataset = conn.getObject("Dataset", obj_id)
                    if dataset is None:
                        return JsonResponse({'error': f'Dataset {obj_id} not found'}, status=404)

                    dataset_group_id = _get_group_id(dataset)
                    dataset_dir = os.path.join(out_dir, f"Dataset_{sanitize_name(dataset.getName())}_{obj_id}")
                    os.makedirs(dataset_dir, exist_ok=True)

                    for img in dataset.listChildren():
                        processed_files += 1
                        fileset = img.getFileset()
                        if fileset is None:
                            errors.append({'image_id': img.id, 'error': 'Image has no Fileset (no original files to save).'})
                            continue

                        # Mirror the CLI `omero download Image:<id> <dir>` behavior:
                        # keep the relative path under the Fileset's template prefix.
                        template_prefix = fileset.getTemplatePrefix() or ""

                        for ofile in fileset.listFiles():
                            try:
                                rel_dir = ofile.path.replace(template_prefix, "", 1)
                                target_dir = os.path.join(dataset_dir, rel_dir)
                                os.makedirs(target_dir, exist_ok=True)

                                target_path = os.path.join(target_dir, ofile.name)

                                if not os.path.exists(target_path):
                                    download_original_file_with_ctx(conn, ofile, target_path, dataset_group_id)
                                    saved_files += 1
                                    destination_path_s.append(target_dir)

                                saves.append({
                                    'image_id': img.id,
                                    'file_name': ofile.name,
                                    'saved_to': target_path
                                })

                            except Exception as e:
                                errors.append({
                                    'image_id': img.id,
                                    'file_name': getattr(ofile, 'name', None),
                                    'error': str(e)
                                })

                elif obj_type == "Plate":
                    original_group = conn.SERVICE_OPTS.getOmeroGroup()
                    plate_group_id = None
                    try:
                        conn.SERVICE_OPTS.setOmeroGroup(-1)  # Search across all groups
                        plate = conn.getObject("Plate", obj_id)
                        if plate is None:
                            return JsonResponse({'error': f'Plate {obj_id} not found'}, status=404)

                        plate_group_id = _get_group_id(plate)
                        conn.SERVICE_OPTS.setOmeroGroup(plate_group_id)

                        # Create plate folder with standardized naming: Plate_{Name}_{ID}
                        plate_name = sanitize_name(plate.getName())
                        plate_dir = os.path.join(out_dir, f"Plate_{plate_name}_{obj_id}")
                        os.makedirs(plate_dir, exist_ok=True)
                        if plate_dir not in destination_path_s:
                            destination_path_s.append(plate_dir)


                        # Build well mapping and collect unique Filesets.
                        # In HCS data, ALL images in a Plate share a single Fileset,
                        # so we must download it once and route files to well dirs
                        # based on the file naming pattern (e.g. "well-A2.ome.tiff" -> Well A2).
                        well_map = {}        # well_name -> {'dir': str, 'id': int, 'image_ids': [int]}
                        image_to_well = {}   # image_id  -> well_name
                        filesets = {}        # fileset_id -> fileset wrapper
                        fileset_images = {}  # fileset_id -> [image_id]

                        for well in plate.listChildren():
                            well_name = well_to_name(well.row, well.column)
                            # Create well folder with standardized naming: Well_{Row}{Column}_{ID}
                            well_dir = os.path.join(plate_dir, f"Well_{well_name}_{well.getId()}")
                            os.makedirs(well_dir, exist_ok=True)

                            image_ids = []
                            for well_sample in well.listChildren():
                                img = well_sample.getImage()
                                image_ids.append(img.id)
                                image_to_well[img.id] = well_name
                                processed_files += 1

                                fileset = img.getFileset()
                                if fileset is not None:
                                    if fileset.id not in filesets:
                                        filesets[fileset.id] = fileset
                                        fileset_images[fileset.id] = []
                                    fileset_images[fileset.id].append(img.id)
                                else:
                                    errors.append({'image_id': img.id, 'error': 'Image has no Fileset (no original files to save).'})

                            well_map[well_name] = {
                                'dir': well_dir,
                                'id': well.getId(),
                                'image_ids': image_ids,
                            }

                        # Download each unique Fileset once and route files to well directories
                        for fs_id, fileset in filesets.items():
                            template_prefix = fileset.getTemplatePrefix() or ""
                            is_shared = len(fileset_images[fs_id]) > 1

                            for ofile in fileset.listFiles():
                                try:
                                    file_name = ofile.name

                                    if is_shared:
                                        # Shared Fileset: route files to wells by file name pattern
                                        target_well_dir = None
                                        matched_well_name = None
                                        img_idx = 0  # default: first image in well

                                        # Parse well name and optional image index from file name.
                                        # Pattern: "well-A2.ome.tiff" -> well A2, image 0
                                        #          "well-C2-2.ome.tiff" -> well C2, image 1 (2nd image)
                                        well_match = re.match(
                                            r'well-([A-Z])(\d+)(?:-(\d+))?',
                                            file_name, re.IGNORECASE,
                                        )
                                        if well_match:
                                            row_letter = well_match.group(1).upper()
                                            col_num = int(well_match.group(2))  # strips leading zeros
                                            matched_well_name = f"{row_letter}{col_num}"
                                            if matched_well_name in well_map:
                                                target_well_dir = well_map[matched_well_name]['dir']
                                            # The "-N" suffix is 1-based; convert to 0-based index
                                            if well_match.group(3):
                                                img_idx = int(well_match.group(3)) - 1

                                        if target_well_dir is None:
                                            # Skip companion/metadata files that don't match the well pattern
                                            # These files (e.g., .ome.xml) are not needed for JIPipe processing
                                            continue

                                        img_id = None
                                        if matched_well_name and matched_well_name in well_map:
                                            img_ids = well_map[matched_well_name]['image_ids']
                                            if img_ids and img_idx < len(img_ids):
                                                img_id = img_ids[img_idx]
                                            elif img_ids:
                                                img_id = img_ids[0]
                                    else:
                                        # Non-shared Fileset: all files belong to one image's well
                                        img_id = fileset_images[fs_id][0]
                                        well_name = image_to_well.get(img_id)
                                        if well_name and well_name in well_map:
                                            target_well_dir = well_map[well_name]['dir']
                                        else:
                                            # Skip files that don't match any well
                                            continue

                                    # Save files directly to well directory with original filename
                                    target_path = os.path.join(target_well_dir, file_name)

                                    if not os.path.exists(target_path):
                                        download_original_file_with_ctx(conn, ofile, target_path, plate_group_id)
                                        saved_files += 1

                                    saves.append({
                                        'image_id': img_id,
                                        'file_name': file_name,
                                        'saved_to': target_path
                                    })

                                except Exception as e:
                                    errors.append({
                                        'file_name': getattr(ofile, 'name', None),
                                        'error': str(e)
                                    })
                    finally:
                        conn.SERVICE_OPTS.setOmeroGroup(original_group)

        # Code for one folder structures (input are OriginalFile ids)
        elif input_key == "file-name":
            for _obj_type, file_id in ids:
                # Get the OriginalFile object directly
                original_file = conn.getObject("OriginalFile", file_id)
                if original_file is None:
                    return JsonResponse({'error': f'OriginalFile with ID {file_id} not found'}, status=404)

                file_group_id = _get_group_id(original_file)

                # Get the filename directly from the OriginalFile object
                file_name = original_file.getName() or original_file.name or f"file_{file_id}"
                
                # Create target directory
                target_dir = out_dir
                os.makedirs(target_dir, exist_ok=True)
                
                target_path = os.path.join(target_dir, file_name)
                
                try:
                    if not os.path.exists(target_path):
                        download_original_file_with_ctx(conn, original_file, target_path, file_group_id)
                        saved_files += 1
                        destination_path_s = target_path

                    saves.append({
                        'file_id': file_id,
                        'file_name': file_name,
                        'saved_to': target_path
                    })
                    processed_files += 1

                except Exception as e:
                    errors.append({
                        'file_id': file_id,
                        'file_name': file_name,
                        'error': str(e)
                    })

        # Code for one folder structures (input are OriginalFile ids)
        elif input_key == "file-names":
            for _obj_type, file_id in ids:
                # Get the OriginalFile object directly
                original_file = conn.getObject("OriginalFile", file_id)
                if original_file is None:
                    return JsonResponse({'error': f'OriginalFile with ID {file_id} not found'}, status=404)

                file_group_id = _get_group_id(original_file)

                # Get the filename directly from the OriginalFile object
                file_name = original_file.getName() or original_file.name or f"file_{file_id}"
                
                # Create target directory
                target_dir = out_dir
                os.makedirs(target_dir, exist_ok=True)
                
                target_path = os.path.join(target_dir, file_name)
                
                try:
                    if not os.path.exists(target_path):
                        download_original_file_with_ctx(conn, original_file, target_path, file_group_id)
                        saved_files += 1
                        destination_path_s.append(target_path)

                    saves.append({
                        'file_id': file_id,
                        'file_name': file_name,
                        'saved_to': target_path
                    })
                    processed_files += 1

                except Exception as e:
                    errors.append({
                        'file_id': file_id,
                        'file_name': file_name,
                        'error': str(e)
                    })

        else:
            return JsonResponse({'error': f'Unsupported input_key: {input_key}'}, status=400)

        status = 200 if not errors else 207  # 207 = partial success
        return JsonResponse({
            'ids': [f"{t}:{i}" for t, i in ids],
            'input_key': input_key,
            'processed_files': processed_files,
            'saved_files': saved_files,
            'saves': saves,
            'errors': errors,
            'destination_path_s': destination_path_s
        }, status=status)

    except KeyError as e:
        return JsonResponse({'error': f'Missing key {e} in request JSON'}, status=400)
    except BaseException as e:
        return JsonResponse({'error': f'{e}', 'trace': traceback.format_exc()}, status=500)


@require_POST
@login_required()
def save_input_to_server(request, conn=None, **kwargs):
    """
    Queue a background download of OMERO objects (Datasets, Plates, or
    OriginalFiles) to a temp directory on the server so they can be used as
    JIPipe workflow input. Expects a JSON body with 'path' (output directory),
    'input_key' (the folder structure mode: 'folder-path', 'folder-paths',
    'file-name', or 'file-names'), and 'ids' (comma-separated prefixed OMERO
    IDs). The download itself runs in a Celery worker
    (download_omero_input_task), so long downloads do not hit web-server/proxy
    timeouts (HTTP 504/500 after ~60s). Poll
    check_input_download_status/<download_id>/ for progress and the result.

    URL: J2O/save_input_to_server/
    param request: Django HTTP request object
    param conn: OMERO connection object (used to capture session + owner info)
    """
    try:
        try:
            payload = json.loads(request.body.decode('utf-8'))
        except Exception as e:
            return JsonResponse({'error': f'Invalid JSON: {e}'}, status=400)

        out_dir = payload['path']
        input_key = payload['input_key']

        # Parse prefixed IDs (e.g. "Dataset:123" -> ("Dataset", 123), "Plate:456" -> ("Plate", 456))
        # Unprefixed numeric IDs default to ("Dataset", id) for backward compatibility
        raw_ids = [x.strip() for x in payload['ids'].split(",") if x.strip()]

        if conn is None:
            return JsonResponse({'error': 'No OMERO connection'}, status=401)

        # Capture session identity while the request-scoped connection is alive;
        # the Celery worker reconnects to OMERO with these credentials
        session_uuid = conn.c.getSessionId()
        host = conn.host
        port = int(conn.port)
        omero_user_name = conn.getUser().getName()

        download_id = uuid.uuid4().hex
        cache.set(
            f"j2o_input_download_{download_id}",
            {"download_id": download_id, "status": "queued", "omero_user": omero_user_name},
            timeout=INPUT_DOWNLOAD_STATUS_TTL,
        )
        download_omero_input_task.apply_async(
            args=[download_id, session_uuid, host, port, out_dir, input_key, raw_ids, omero_user_name],
            task_id=download_id,
            ignore_result=True,
        )
        return JsonResponse({'download_id': download_id, 'status': 'queued'}, status=202)

    except KeyError as e:
        return JsonResponse({'error': f'Missing key {e} in request JSON'}, status=400)
    except BaseException as e:
        return JsonResponse({'error': f'{e}', 'trace': traceback.format_exc()}, status=500)


@require_GET
@login_required()
def check_input_download_status(request, download_id: str, conn=None, **kwargs) -> JsonResponse:
    """
    Return the status/result of a background input download started by
    save_input_to_server. Status payloads are stored in the shared cache by
    download_omero_input_task (J2O.tasks): queued -> running -> done | error.

    URL: J2O/check_input_download_status/<download_id>/
    param request: Django HTTP request object
    param download_id: Unique identifier returned by save_input_to_server
    param conn: OMERO connection object (used for ownership checks)
    """
    try:
        if conn is None:
            return JsonResponse({'error': 'No OMERO connection'}, status=401)

        data = cache.get(f"j2o_input_download_{download_id}")
        if data is None:
            return JsonResponse({'error': f'Unknown or expired download_id: {download_id}'}, status=404)

        # Only the user who started the download may read its status
        if data.get("omero_user") != conn.getUser().getName():
            return JsonResponse({'error': 'Not allowed to read this download status'}, status=403)

        return JsonResponse(data, status=200)

    except BaseException as e:
        return JsonResponse({'error': f'{e}', 'trace': traceback.format_exc()}, status=500)


@require_POST
@login_required()
def save_to_omero(request, conn=None, **kwargs):
    """
    Import files from a temp directory into an OMERO Dataset as Images/attachments 
    using the OMERO API. Expects a JSON body with 'path' (directory to import from), 
    'project_id' (destination OMERO project), and optional 'dataset_name', 'recursive', 
    and 'patterns' fields.

    POST JSON:
    {
      "path": "/abs/path/to/dir",
      "project_id": 123,
      "dataset_name": "My New Dataset",   // optional; defaults to basename(path)
      "recursive": true,                  // optional (default true)
      "patterns": ["*.tif","*.czi"],     // optional; omit = all files
    }
    Behavior:
      - Creates (or reuses) Dataset in Project
      - Imports files as Images into that Dataset using embedded CLI bound to current conn
      - No session ID string and no username/password required
      - Uses per-call Ice context to set the group (works across OMERO versions)

    URL: J2O/save_to_omero/
    param request: Django HTTP request object
    param conn: OMERO connection object (optional, used for user context)
    """
    DEFAULT_PROJECT_NAME = "JipipeResultsDefault"
    try:
        # Parse body
        try:
            payload = json.loads(request.body.decode("utf-8"))
        except Exception as e:
            return JsonResponse({"error": f"Invalid JSON: {e}"}, status=400)

        root_dir     = payload["path"]
        project_id   = int(payload["project_id"])
        dataset_name = payload.get("dataset_name") or os.path.basename(os.path.abspath(root_dir)) or "Imported Dataset"
        recursive    = bool(payload.get("recursive", True))
        patterns     = payload.get("patterns")
        log_path = payload.get("log_file_path")

        if conn is None:
            return JsonResponse({"error": "No OMERO connection"}, status=401)
        if not os.path.isdir(root_dir):
            return JsonResponse({"error": f"Path not found or not a directory: {root_dir}"}, status=400)

        # Ensure project exists
        project = conn.getObject("Project", project_id)
        if project is None:
            # Try to find an existing default project by name (in current group context)
            default_project = next(conn.getObjects("Project", attributes={'name': DEFAULT_PROJECT_NAME}), None)

            if default_project is None:
                # Create a new default project
                pr = ProjectI()
                pr.setName(rstring(DEFAULT_PROJECT_NAME))
                pr = conn.getUpdateService().saveAndReturnObject(pr)  # saved in current group/security context
                project = conn.getObject("Project", pr.id.val)        # wrap as gateway object
            else:
                project = default_project
        
            # From here on, use this project
            project_id = project.getId()

        # ---- Per-call Ice context: force saves into the project's group ----
        gid = project.getDetails().group.id.val
        ctx = {"omero.group": str(gid)}  # <- key bit; no SecurityContext/ServiceOptions needed
        u = conn.c.sf.getUpdateService()  # raw proxy so we can pass _ctx explicitly
        # -------------------------------------------------------------------

        # Ensure (or create) dataset in project using per-call context
        ds_obj = None
        for d in project.listChildren():
            if d.getName() == dataset_name:
                ds_obj = d
                break
        if ds_obj is None:
            ds_m = omodel.DatasetI()
            ds_m.setName(rstring(dataset_name))
            ds_m.setDescription(rstring(f"Bulk import from {root_dir}"))
            ds_m = u.saveAndReturnObject(ds_m, _ctx=ctx)

            link = omodel.ProjectDatasetLinkI()
            link.setParent(project._obj)
            link.setChild(ds_m)
            u.saveAndReturnObject(link, _ctx=ctx)

            dataset_id = ds_m.id.val
        else:
            dataset_id = ds_obj.getId()


        # ---- Attach log.txt to the Dataset using ONLY raw services + the same ctx ----
        attached = []

        if log_path and os.path.isfile(log_path):
            basename = os.path.basename(log_path)

            # 0) Check if a FileAnnotation with the same OriginalFile name is already linked to the Dataset
            q = conn.getQueryService()
            params = omero.sys.ParametersI()
            params.addId(dataset_id)
            params.addString("fname", basename)

            hql = """
                select fa
                from DatasetAnnotationLink dal
                join dal.child fa
                join fa.file f
                where dal.parent.id = :id
                and f.name = :fname
            """

            existing = q.findAllByQuery(hql, params, _ctx=ctx)
            if existing and len(existing) > 0:
                # A file with the same name is already attached to this Dataset; do nothing.
                # (If you prefer, you could log/print a message here.)
                pass
            else:
                # 1) Create an OriginalFile in the target group
                of = omodel.OriginalFileI()
                of.setName(rstring(os.path.basename(log_path)))
                of.setPath(rstring("/"))  # logical server-side path; avoid local absolute paths here
                of.setSize(rlong(os.path.getsize(log_path)))
                of.setMimetype(rstring("text/plain"))
                of = u.saveAndReturnObject(of, _ctx=ctx)  # IMPORTANT: saved with proper group

                # 2) Upload bytes via RawFileStore (note: use createRawFileStore)
                rfs = conn.c.sf.createRawFileStore()
                try:
                    rfs.setFileId(of.getId().getValue(), _ctx=ctx)
                    with open(log_path, "rb") as fh:
                        offset = 0
                        while True:
                            chunk = fh.read(64 * 1024)
                            if not chunk:
                                break
                            rfs.write(chunk, offset, len(chunk), _ctx=ctx)
                            offset += len(chunk)
                    rfs.save(_ctx=ctx)
                finally:
                    rfs.close()

                # 3) Create FileAnnotation referencing the OriginalFile
                fa = omodel.FileAnnotationI()
                fa.setFile(omodel.OriginalFileI(of.getId().getValue(), False))
                fa.setNs(rstring("omero.jipipe/log"))  # optional namespace
                fa = u.saveAndReturnObject(fa, _ctx=ctx)

                # 4) Link FileAnnotation -> Dataset
                dal = omodel.DatasetAnnotationLinkI()
                dal.setParent(omodel.DatasetI(dataset_id, False))
                dal.setChild(omodel.FileAnnotationI(fa.getId().getValue(), False))
                u.saveAndReturnObject(dal, _ctx=ctx)
                attached.append({"file": log_path, "type": "attachment"})
            # -----------------------------------------------------------------------------

        # Gather candidate files
        candidates = _gather_files(root_dir, recursive=recursive, patterns=patterns)
        if not candidates:
            # Still return success (no error)
            return JsonResponse({
                "ok": True,
                "nothing_to_upload": True,
                "message": "No matching files found; nothing uploaded.",
                "project_id": project_id,
                "dataset_id": dataset_id,
                "dataset_name": dataset_name,
                "root_dir": root_dir,
                "recursive": recursive,
                "patterns": patterns,
                "files_considered": 0,
                "files_imported": 0,
                "files_attached": len(attached),   # log attachment count if any
                "files_skipped": 0,
                "results": attached,               # include log attachment results if you made them
                "errors": [],
                "stdout": "",
                "stderr": "",
            }, status=200)
        
        # Decide what we consider importable image files
        IMAGE_EXTS = {".tif", ".tiff", ".png", ".jpg", ".jpeg", ".dv", ".czi", ".nd2", ".lif", ".ics", ".ids", ".svs", ".mrxs"}
        files_for_import = [p for p in candidates if os.path.splitext(p)[1].lower() in IMAGE_EXTS]
        files_for_attach = [p for p in candidates if p not in files_for_import]

        results, errors = [], []

        if files_for_attach:
            for apath in files_for_attach:
                try:
                    of = omodel.OriginalFileI()
                    of.setName(rstring(os.path.basename(apath)))
                    of.setPath(rstring("/"))
                    of.setSize(rlong(os.path.getsize(apath)))
                    mt, _ = mimetypes.guess_type(apath)
                    of.setMimetype(rstring(mt or "application/octet-stream"))
                    of = u.saveAndReturnObject(of, _ctx=ctx)

                    rfs = conn.c.sf.createRawFileStore()
                    try:
                        rfs.setFileId(of.getId().getValue(), _ctx=ctx)
                        with open(apath, "rb") as fh:
                            offset = 0
                            while True:
                                chunk = fh.read(64 * 1024)
                                if not chunk:
                                    break
                                rfs.write(chunk, offset, len(chunk), _ctx=ctx)
                                offset += len(chunk)
                        rfs.save(_ctx=ctx)
                    finally:
                        rfs.close()

                    fa = omodel.FileAnnotationI()
                    fa.setFile(omodel.OriginalFileI(of.getId().getValue(), False))
                    fa.setNs(rstring("omero.jipipe/attachment"))
                    fa = u.saveAndReturnObject(fa, _ctx=ctx)

                    dal = omodel.DatasetAnnotationLinkI()
                    dal.setParent(omodel.DatasetI(dataset_id, False))
                    dal.setChild(omodel.FileAnnotationI(fa.getId().getValue(), False))
                    u.saveAndReturnObject(dal, _ctx=ctx)

                    attached.append({"file": apath, "type": "attachment"})
                except Exception as e:
                    errors.append({"file": apath, "error": f"attach failed: {e}"})

        imported = 0

        if files_for_import:
            base_args = [
                "import",
                "-g", str(gid),
                "-T", f"Dataset:{dataset_id}",
                "--no-upgrade-check",
            ]
            full_args = base_args + files_for_import

            buf_out, buf_err = io.StringIO(), io.StringIO()
            try:
                cli = CLI()
                cli.loadplugins()
                cli.set_client(conn.c)
                with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                    cli.invoke(full_args, strict=True)

                for fpath in files_for_import:
                    results.append({"file": fpath, "type": "image"})
                    imported += 1

            except NonZeroReturnCode as nz:
                # Surface BOTH streams so we don't lose the real message
                err_text = "\n".join([buf_err.getvalue().strip(), buf_out.getvalue().strip()]).strip()
                return JsonResponse({
                    "error": err_text or f"OMERO import failed (exit code {getattr(nz, 'returncode', '?')})",
                    "project_id": project_id,
                    "dataset_id": dataset_id,
                    "dataset_name": dataset_name,
                    "root_dir": root_dir,
                    "recursive": recursive,
                    "patterns": patterns,
                    "files_for_import": files_for_import,
                    "files_for_attach": files_for_attach,
                }, status=500)
            except Exception as e:
                return JsonResponse({"error": str(e), "trace": traceback.format_exc()}, status=500)
        else:
            # No images to import; that's fine if we attached something
            pass

        status = 200 if not errors else 207
        return JsonResponse({
            "project_id": project_id,
            "dataset_id": dataset_id,
            "dataset_name": dataset_name,
            "root_dir": root_dir,
            "recursive": recursive,
            "patterns": patterns,
            "files_considered": len(candidates),
            "files_imported": imported,
            "files_attached": len(attached),
            "files_skipped": len(candidates) - imported - len(attached),
            "results": results + attached,
            "errors": errors,
            "stdout": (buf_out.getvalue().strip() if files_for_import else ""),
            "stderr": (buf_err.getvalue().strip() if files_for_import else ""),
        }, status=status)

    except KeyError as e:
        return JsonResponse({"error": f"Missing key {e} in request JSON"}, status=400)
    except BaseException as e:
        return JsonResponse({"error": f"{e}", "trace": traceback.format_exc()}, status=500)

def _gather_files(root_dir, recursive=True, patterns=None):
    """
    Gather a de-duplicated list of file paths under a directory.

    param root_dir: Path to the directory whose files should be gathered
    param recursive: Bool. If True, walk subdirectories; if False, list only files directly in root_dir
    param patterns: Optional list of fnmatch glob patterns to filter filenames by
    """
    if not recursive:
        files = [os.path.join(root_dir, f) for f in os.listdir(root_dir)
                 if os.path.isfile(os.path.join(root_dir, f))]
        if patterns:
            files = [p for p in files
                     if any(fnmatch.fnmatch(os.path.basename(p), pat) for pat in patterns)]
        return list(dict.fromkeys(files))
    out = []
    for base, _, fs in os.walk(root_dir):
        for f in fs:
            if not patterns or any(fnmatch.fnmatch(f, pat) for pat in patterns):
                out.append(os.path.join(base, f))
    return list(dict.fromkeys(out))