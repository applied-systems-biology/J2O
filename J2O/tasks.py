from celery import shared_task
import json, os, logging, traceback
from pathlib import Path
from datetime import datetime
from django.core.cache import cache
import podman
from podman.errors import ImageNotFound, NotFound, APIError
from JIPipePlugin import settings
import time
from omero.gateway import BlitzGateway
from .services import save_to_omero, remove_temp_directories, get_subdirectories

CPU_PERIOD = settings.CPU_PERIOD
PER_JOB_CPU_QUOTA = settings.PER_JOB_CPU_QUOTA
PER_JOB_MEM_LIMIT = settings.PER_JOB_MEM_LIMIT
GPU_DEVICES = settings.GPU_DEVICES
GPU_COUNT = settings.GPU_COUNT
GPU_RESERVATION_TTL = int(settings.GPU_RESERVATION_TTL) if settings.GPU_RESERVATION_TTL != None else settings.GPU_RESERVATION_TTL
JIPIPE_ARTIFACTS_DIR = settings.JIPIPE_ARTIFACTS_DIR

# Time (in seconds) to keep input-download status entries in the shared cache before expiring
INPUT_DOWNLOAD_STATUS_TTL = 6 * 60 * 60


class GPUReservationError(RuntimeError):
    """Raised when no GPU could be reserved within the timeout."""
    pass


def reserve_gpu(job_uuid: str, log: logging.Logger) -> int | None:
    """Try to reserve an exclusive GPU for *job_uuid* via Redis.

    Returns the GPU index on success, or ``None`` when the scheduler is
    disabled (``GPU_COUNT == 0``). Also does not reserve GPU when no device is listed in GPU_DEVICES.

    Raises ``RuntimeError`` if no GPU is available.

    param job_uuid: Unique identifier of the JIPipe job requesting the GPU
    param log: Logger used to record reservation success/failure messages
    """
    if GPU_COUNT <= 0 or not GPU_DEVICES:
        return None  # scheduler disabled – caller will fall back to GPU_DEVICES

    deadline = time.monotonic()

    while True:
        for gpu_idx in range(GPU_COUNT):
            key = f"j2o_gpu_reserved_{gpu_idx}"
            # cache.add() is atomic (Redis SETNX) – only succeeds if key is absent
            if cache.add(key, job_uuid, timeout=GPU_RESERVATION_TTL):
                log.info("Reserved GPU %d for job %s", gpu_idx, job_uuid)
                return gpu_idx

        # All GPUs are reserved – wait or give up
        if time.monotonic() >= deadline:
            raise GPUReservationError(
                f"No GPU available. "
                f"All GPUs are reserved by other J2O jobs."
            )
        time.sleep(2)


def release_gpu(gpu_idx: int, job_uuid: str, log: logging.Logger) -> None:
    """
    Release a GPU reservation, but only if it still belongs to *job_uuid*.

    param gpu_idx: Index of the GPU reservation to release (None is a no-op)
    param job_uuid: Unique identifier of the JIPipe job that owns the reservation
    param log: Logger used to record release/override messages
    """
    if gpu_idx is None:
        return
    key = f"j2o_gpu_reserved_{gpu_idx}"
    current_owner = cache.get(key)
    if current_owner == job_uuid:
        cache.delete(key)
        log.info("Released GPU %d from job %s", gpu_idx, job_uuid)
    else:
        log.warning(
            "GPU %d reservation was already taken over by another job (expected %s, found %s). "
            "Skipping release to avoid stealing.",
            gpu_idx, job_uuid, current_owner,
        )

"""
This task runs an ephemeral container that will execute the provided .jip file using JIPipe.
It utilizes a temporary filesystem for input/output handling and will update the redis cache to track active tasks.
After it finishes, the container is removed, but the output will in the temporary filesystem until it is uploaded to OMERO later on.

param session_uuid: Unqiue identifier of a OMERO web session. Used to connect back to the web session.
param host: Host address of the OMERO web client. Used to connect back to the web session.
param port: Port of the OMERO web client. Used to connect back to the web session.
param jipipe_project_config: JSON configuration of the JIPipe project (the contents of the selected .jip file)
param parameter_override_json: JSON file mapping override values to node parameters. Used to apply user config to workflow.
param user_directory_override_json: JSON file mapping input/output user directories to OMERO data objects.
param job_uuid: Unique identifier for the JIPipe job
param omero_user_name: Username of the OMERO user running the job for tracking ownership of jobs
param jipipe_log_file_path: Path to the log file for the JIPipe job
param jipipe_version: Integer used to identify the major JIPipe version used in the workflow. Used to pull the correct image from Docker Hub.
param temp_input: Path to the temporary input directory in the filesystem to store JIPipe input
param temp_output: Path to the temporary output directory in the filesystem to store JIPipe output
param requires_gpu: Boolean to identify wether GPU needs to be used or not.
param override_DOM_elements_map: Dictionary that maps user input to DOM elements. Necessary to retain information after DOM elements get reloaded. 
param uuid_to_project_id_map: Dictionary that maps the UUID of the folder in the temp_output directory to the ID of the destination project in OMERO.
param start_time: Start time to be attached to the dataset as a key-value pair.
param run_metadata: Workflow execution-specific metadata to be attached to result dataset as key-value pairs.
"""
@shared_task(bind=True, acks_late=True)
def run_jipipe_ephemeral(self, session_uuid, host, port, jipipe_project_config: dict, parameter_override_json: dict, user_directory_override_json: dict, 
                         job_uuid: str, omero_user_name: str, jipipe_log_file_path: str, jipipe_version: int, temp_input: str, temp_output: str | None = None, 
                         requires_gpu: bool = False, override_DOM_elements_map=None, uuid_to_project_id_map=None, start_time=None, run_metadata=None):


    # Connect to OMERO session
    conn = BlitzGateway(host=host, port=port)
    ok = conn.connect(sUuid=session_uuid)

    # Raise connection error if session can't be reached
    if not ok:
        raise ConnectionError("Unable to connect to OMERO session. Files will NOT be saved to OMERO!")
    
    # Enable keepAlive to outmaneuver session dying during long tasks when the browser is closed
    conn.c.enableKeepAlive(300)

    # Initialize logging
    log = logging.getLogger(__name__)

    # Record the actual execution start time (wall clock when the task body begins)
    execution_start = datetime.now()

    # Empty container variable
    container = None
    reserved_gpu = None  # track GPU index for cleanup

    try:
        # Pre-flight: ensure artifacts directory exists and is writable
        artifacts_path = Path(JIPIPE_ARTIFACTS_DIR)
        if not artifacts_path.is_dir():
            try:
                artifacts_path.mkdir(parents=True, exist_ok=True)
            except PermissionError:
                raise RuntimeError(
                    f"JIPipe artifacts directory '{JIPIPE_ARTIFACTS_DIR}' does not exist "
                    f"and cannot be created by the current user (permission denied). "
                    f"Please ask your system administrator to run: "
                    f"sudo mkdir -p {JIPIPE_ARTIFACTS_DIR} && "
                    f"sudo chown -R $(whoami) {JIPIPE_ARTIFACTS_DIR}"
                )
        if not os.access(JIPIPE_ARTIFACTS_DIR, os.W_OK):
            raise RuntimeError(
                f"JIPipe artifacts directory '{JIPIPE_ARTIFACTS_DIR}' is not writable. "
                f"Please ask your system administrator to run: "
                f"sudo chown -R $(whoami) {JIPIPE_ARTIFACTS_DIR}"
            )

        # Client for Podman (use CONTAINER_HOST, or fall back to the default rootless socket)
        base_url = os.environ.get("CONTAINER_HOST") or f"unix:///run/user/{os.getuid()}/podman/podman.sock"
        client = podman.PodmanClient(base_url=base_url)  # Podman REST API client

        # Dump input into temp directory
        if not (Path(temp_input) / "project.jip").is_file(): # Create project.jip for non RO-crate projects
            (Path(temp_input) / "project.jip").write_text(json.dumps(jipipe_project_config))
        (Path(temp_input) / "JIPipeProject_Parameter_Override.json").write_text(json.dumps(parameter_override_json))
        (Path(temp_input) / "JIPipeProject_User_Directory_Override.json").write_text(json.dumps(user_directory_override_json))

        # Run the container on the image corresponding to the JIPipe version
        repo    = f"docker.io/mariuswank/jipipe_headless"
        tag     = str(jipipe_version)
        image   = f"docker.io/mariuswank/jipipe_headless:{jipipe_version}"
        name    = f"jipipe-{jipipe_version}-{job_uuid[:8]}"

        
        # Stream layer-by-layer progress as JSON events
        for evt in client.images.pull(
                repository=repo,
                tag=tag,
                stream=True,          # <- stream progress
                decode=True,          # <- yield dicts, not bytes
                policy="newer"      # <- only pull if newer version exists
            ):

            stream = evt.get("stream")
            with open(jipipe_log_file_path, "a") as logfile:
                logfile.write(f"[pull] {stream}")

        with open(jipipe_log_file_path, "a") as logfile:
                logfile.write(f"\n[pull] Found image {image}")

        command = [
            "run",
            "--project",              f"{temp_input}/project.jip",
            "--overwrite-parameters", f"{temp_input}/JIPipeProject_Parameter_Override.json",
            "--overwrite-user-directories", f"{temp_input}/JIPipeProject_User_Directory_Override.json",
            "--output-folder",        f"{temp_output}",
        ]

        if jipipe_version >= 5:
             command.append("--fast-init")

        # Determine GPU device list and environment based on requires_gpu flag and scheduler state
        container_env = {}

        if not requires_gpu:
            # CPU-only workflow: no GPU devices needed
            device_list = []
            with open(jipipe_log_file_path, "a") as logfile:
                logfile.write("\n[gpu] CPU-only workflow – GPU passthrough disabled\n")
        else:
            # GPU workflow: reserve a GPU (or fall back to GPU_DEVICES when scheduler is disabled)
            reserved_gpu = reserve_gpu(job_uuid, log)

            if reserved_gpu is not None:
                # Scheduler enabled: pass all GPUs via CDI but restrict visibility
                # to a single GPU using NVIDIA_VISIBLE_DEVICES env var.
                # This works on WSL2 and bare metal without needing per-GPU CDI specs.
                device_list = [GPU_DEVICES] if GPU_DEVICES else []
                container_env["NVIDIA_VISIBLE_DEVICES"] = str(reserved_gpu)
                with open(jipipe_log_file_path, "a") as logfile:
                    logfile.write(f"\n[gpu] Assigned GPU {reserved_gpu} to job {job_uuid} (NVIDIA_VISIBLE_DEVICES={reserved_gpu})\n")
            else:
                # Scheduler disabled: use the static GPU_DEVICES setting
                device_list = [d.strip() for d in GPU_DEVICES.split(",") if d.strip()] if GPU_DEVICES else []
                with open(jipipe_log_file_path, "a") as logfile:
                    if device_list:
                        logfile.write(f"\n[gpu] Using static GPU devices: {device_list}\n")
                    else:
                        logfile.write("\n[gpu] No GPU devices configured\n")

        # Build container run kwargs; only include cgroup limits when configured.
        # When CPU_PERIOD/PER_JOB_CPU_QUOTA/PER_JOB_MEM_LIMIT are None (default),
        # no limits are applied — the container uses all available host resources.
        run_kwargs = dict(
            image=image,
            command=command,
            name=name,
            detach=True,
            auto_remove=False,
            mounts=[
                {"type": "bind", "source": str(temp_input),  "target": temp_input},
                {"type": "bind", "source": str(temp_output), "target": temp_output},
                {"type": "bind", "source": JIPIPE_ARTIFACTS_DIR, "target": "/root/.local/share/JIPipe/artifacts"},
            ],
            environment=container_env,
            devices=device_list,
            stdout=True,
            stderr=True,
        )

        if CPU_PERIOD and PER_JOB_CPU_QUOTA:
            run_kwargs["cpu_period"] = CPU_PERIOD
            run_kwargs["cpu_quota"] = PER_JOB_CPU_QUOTA
            with open(jipipe_log_file_path, "a") as logfile:
                logfile.write(f"\n[cgroup] CPU limits applied (period={CPU_PERIOD}, quota={PER_JOB_CPU_QUOTA})\n")

        if PER_JOB_MEM_LIMIT:
            run_kwargs["mem_limit"] = PER_JOB_MEM_LIMIT
            with open(jipipe_log_file_path, "a") as logfile:
                logfile.write(f"\n[cgroup] Memory limit applied (mem_limit={PER_JOB_MEM_LIMIT})\n")

        container = client.containers.run(**run_kwargs)

        # Stream the log
        while True:
            for chunk in container.logs(stream=True, follow=True):
                decoded = chunk.decode().rstrip("\n")
                if decoded:
                    with open(jipipe_log_file_path, "a") as logfile:
                        logfile.write(f"\n{decoded}")
            
            container.reload()
            if bool(container.attrs.get("State", {}).get("Running")):
                 continue
            else:
                 break

        
        exit_code = container.wait(condition="exited")
        with open(jipipe_log_file_path, "a") as logfile:
            logfile.write("\nJIPipe container exited with code {}\n".format(str(exit_code)))

        if exit_code != 0 and exit_code < 128:
            raise RuntimeError

    except (ImageNotFound, NotFound) as err:
        # tag doesn't exist or pull failed
        log.error("Docker image not found: %s", err)
        with open(jipipe_log_file_path, "a") as logfile:
                logfile.write("\n[J2O_ERROR] The requested docker image was not found. Check if the JIPipe version you used creating the .jip file is supported by the plugin!\n")
                logfile.write("Stopping task!\n")

    except GPUReservationError as err:
        log.error("GPU reservation failed: %s", err)
        with open(jipipe_log_file_path, "a") as logfile:
            logfile.write(f"\n[J2O_ERROR] GPU reservation failed: {err}\n")
            logfile.write("Stopping task!\n")

    except RuntimeError as err:
        log.error("Unexpected error in JIPipe task: %s. Check the JIPipe log!", err)
        with open(jipipe_log_file_path, "a") as logfile:
            logfile.write("\n[J2O_ERROR] Unexpected error in JIPipe execution. Check the JIPipe log above.\n")
            logfile.write("Stopping task!\n")

    except APIError as err:
        err_msg = str(err)
        log.error("Error in podman API: %s", err)
        with open(jipipe_log_file_path, "a") as logfile:
            logfile.write(f"\n[J2O_ERROR] Podman API error: {err}\n")
            if "cgroup controller" in err_msg.lower():
                logfile.write(
                    "\n[J2O_ERROR] This error is caused by missing cgroup controller delegation.\n"
                    "On cgroups v2, the cpu and memory controllers must be delegated to the\n"
                    "rootless Podman user for CPU/memory limits to be enforced.\n\n"
                    "To fix this on WSL2 (with systemd), run inside WSL:\n"
                    "  sudo mkdir -p /etc/systemd/system/user@.service.d\n"
                    "  sudo tee /etc/systemd/system/user@.service.d/delegate.conf <<EOF\n"
                    "  [Service]\n"
                    "  Delegate=cpu memory pids\n"
                    "  EOF\n"
                    "  Then restart WSL (wsl --shutdown from PowerShell).\n\n"
                    "Alternatively, add a boot command to /etc/wsl.conf:\n"
                    "  [boot]\n"
                    "  command=\"mkdir -p /sys/fs/cgroup/user.slice && echo +cpu +memory +pids > /sys/fs/cgroup/cgroup.subtree_control\"\n"
                    "  Then restart WSL.\n"
                )
            if "libcuda.so" in err_msg.lower() or "/usr/lib/wsl/drivers" in err_msg.lower():
                logfile.write(
                    "\n[J2O_ERROR] NVIDIA/WSL GPU passthrough appears broken. "
                    "The Podman NVIDIA CDI spec likely points to a stale libcuda.so path. "
                    "Run: sudo rm -f /etc/cdi/nvidia.yaml /var/run/cdi/nvidia.yaml && "
                    "sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml && "
                    "nvidia-ctk cdi list\n"
                )
            logfile.write("Stopping task!\n")

    finally:
        if container is not None:
            container.remove(force=True)

        # Release GPU reservation (no-op if no GPU was reserved)
        release_gpu(reserved_gpu, job_uuid, log)

        try:
            # Get temp_output_directories
            output_subdirs = get_subdirectories(temp_output)

            # Finalize run metadata: compute total execution duration and merge in base info
            execution_end = datetime.now()
            execution_duration_seconds = (execution_end - execution_start).total_seconds()
            final_run_metadata = dict(run_metadata) if run_metadata else {}
            final_run_metadata.setdefault("OMERO user", omero_user_name)
            final_run_metadata.setdefault("Start time", start_time)
            final_run_metadata.setdefault("Execution time (seconds)", f"{execution_duration_seconds:.1f}")

            with open(jipipe_log_file_path, "a") as logfile:
                logfile.write(f"\nSaving processed data to OMERO, please wait...\n")

            num_imported_files = 0
            num_attached_files = 0
            for dir in output_subdirs:
                folder_uuid = dir # Folder name of the output corresponding to the UI element where the user selects output project
                dataset_name_DOM_element = override_DOM_elements_map.get(f"{folder_uuid}/dataset-name")
            
                if not dataset_name_DOM_element:
                    continue

                path_to_output_folder = f"{temp_output}/{folder_uuid}" # Actual filesystem path where output is put by jipipe via export nodes
                dataset_name = dataset_name_DOM_element["value"] if dataset_name_DOM_element["value"] != "" else f"{dataset_name_DOM_element['placeholder']}@{start_time}"  # Custom name for the dataset that will be created
                project_id = uuid_to_project_id_map[folder_uuid]  # Target project in which the dataset will be created

                # Save results to OMERO (including the run metadata as a MapAnnotation)
                save_response = save_to_omero(host, port, session_uuid, path_to_output_folder, jipipe_log_file_path, project_id, dataset_name, recursive=False, patterns=None, run_metadata=final_run_metadata)
                num_imported_files += save_response["files_imported"]
                num_attached_files += save_response["files_attached"]
            
            # Write summary of saved files to log
            with open(jipipe_log_file_path, "a") as logfile:    
                logfile.write(f"\nSaved {num_imported_files} image(s) and attached {num_attached_files} non-image file(s)!\n")

        except Exception as err:
            err_msg = str(err)
            log.error("Error saving results to OMERO: %s", err)
            with open(jipipe_log_file_path, "a") as logfile:
                logfile.write(f"\n[J2O_ERROR] Error saving results to OMERO: {err}\n")
        finally:
            try:
                with open(jipipe_log_file_path, "a") as logfile:
                    logfile.write("\nClearing temporary files...\n")
                # Clean filesystem
                remove_temp_directories([temp_input, temp_output])
            except Exception as err:
                err_msg = str(err)
                log.error("Error cleaning temp dirs: %s", err)
                with open(jipipe_log_file_path, "a") as logfile:
                    logfile.write(f"\n[J2O_ERROR] Error cleaning temp dirs: {err}\n")
            finally:
                with open(jipipe_log_file_path, "a") as logfile:
                    logfile.write("\nClean-up finished!\n")

                # Clean redis cache
                user_key = f"active_jipipe_jobs_{omero_user_name}"
                active = cache.get(user_key, [])
                active = [job for job in active if job["job_uuid"] != job_uuid]
                cache.set(user_key, active, timeout=None)

                if conn:
                    conn.close(hard=False)


@shared_task(bind=True, acks_late=True)
def download_omero_input_task(self, download_id: str, session_uuid: str, host: str, port: int,
                              out_dir: str, input_key: str, raw_ids: list, omero_user_name: str):
    """
    Download OMERO input objects (Datasets, Plates, or OriginalFiles) to the
    server filesystem in the background so that long downloads do not hit
    web-server/proxy timeouts (HTTP 504/500 after ~60s).

    Runs the download logic from J2O.views.run_input_download with an
    independent BlitzGateway connection bound to the OMERO web session and
    publishes progress via the shared Django cache (Redis), which both the web
    process and the Celery workers can read. Status payload structure:

    {"download_id": ..., "status": "queued"|"running"|"done"|"error",
     "omero_user": <owning user>, "http_status": <view status on completion>,
     "result": <JSON result of the download on success>,
     "error": <error message on failure>, "trace": <traceback on failure>}

    URL: dispatched by J2O/save_input_to_server/, polled via J2O/check_input_download_status/<download_id>/
    param download_id: Unique identifier of the download (also used as the Celery task id and cache key suffix)
    param session_uuid: Unique identifier of a OMERO web session. Used to connect back to the web session.
    param host: Host address of the OMERO web client. Used to connect back to the web session.
    param port: Port of the OMERO web client. Used to connect back to the web session.
    param out_dir: Absolute path of the destination directory on the server filesystem
    param input_key: Folder structure mode: 'folder-path', 'folder-paths', 'file-name', or 'file-names'
    param raw_ids: List of prefixed OMERO IDs (e.g. "Dataset:123") to download
    param omero_user_name: Username of the OMERO user who started the download (used for ownership checks)
    """
    # Deferred import: J2O.views imports J2O.tasks at module level, so a
    # module-level import here would create a circular import.
    from J2O.views import run_input_download

    status_key = f"j2o_input_download_{download_id}"

    def publish_status(status, **extra):
        payload = {"download_id": download_id, "status": status, "omero_user": omero_user_name}
        payload.update(extra)
        cache.set(status_key, payload, timeout=INPUT_DOWNLOAD_STATUS_TTL)

    # Connect to OMERO session
    conn = BlitzGateway(host=host, port=port)
    try:
        ok = conn.connect(sUuid=session_uuid)
        if not ok:
            publish_status("error", error="Unable to connect to OMERO session for background download")
            return

        # Enable keepAlive to outmaneuver the session dying during long downloads when the browser is closed
        conn.c.enableKeepAlive(300)

        publish_status("running")

        # Reuse the exact download logic of the former synchronous view
        response = run_input_download(conn, out_dir, input_key, raw_ids)

        try:
            body = json.loads(response.content.decode("utf-8"))
        except Exception:
            body = None

        if 200 <= response.status_code < 400:
            publish_status("done", http_status=response.status_code, result=body)
        elif isinstance(body, dict) and body.get("error"):
            # Structured error payload from the download logic (e.g. missing objects, unsupported input_key)
            publish_status("error", http_status=response.status_code, error=body["error"])
        else:
            publish_status("error", http_status=response.status_code,
                           error=response.content.decode("utf-8", errors="replace")[:2000])
    except BaseException as err:
        publish_status("error", error=str(err), trace=traceback.format_exc())
    finally:
        if conn:
            conn.close(hard=False)