import argparse
import getpass
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import platform

mod_dir = os.path.join(os.environ["RR_ROOT"], "SDK", "External", "Python")
if mod_dir not in sys.path:
    sys.path.append(mod_dir)
import rr_python_utils.connection as rr_connect  # noqa: E402
import rrJob  # noqa: E402

import ayon_env_cache  # noqa: E402

logs = []


class InjectEnvironment:
    """Creates rrEnv file.

    RR evnList has limitation on 2000 characters, which might not be enough.
    This script should be triggered by render jobs that were published from
    Ayon, it uses .json metadata to parse context and required Ayon launch
    environments to generate environment variable file for particular context.

    This file is converted into rrEnv file.

    Render job already points to non-existent location which got filled only
    by this process. (Couldn't figure way how to attach new file to existing
    job.) The location is passed as 'filepath' argument, its '.allos'
    extension is replaced by '.bat' or '.sh'. It should be local to the
    render node, so workers of a job don't overwrite each other's file.

    Expected set environments on RR worker:
    - AYON_SERVER_URL
    - AYON_API_KEY - API key to Ayon server, most likely from service account
    - AYON_EXECUTABLE - locally accessible path for `ayon_console`
    (could be removed if it would be possible to have it in renderApps config
    and to be accessible from there as there it is required for publish jobs).
    - AYON_FILTER_ENVIRONMENTS - potential black list of unwanted environment
    variables (separated by ';') - will be filtered out from created .rrEnv.
    - AYON_SITE_ID - optional, enables sharing of extracted environments
    between workers of a job with the same site id, user and OS. Only one
    of them runs the extraction, the others reuse its result from
    '.ayon_env_cache' folder in the job's image directory.

    Optional job environments:
    - AYON_EXTRACT_ENVIRONMENT_TIMEOUT - seconds a worker waits for another
    one to extract the shared environments (default 60).
    - AYON_ENV_CACHE_PER_HOST - share extracted environments only on the
    same host, e.g. for host specific environments.

    Ayon submission job must be adding this line to .xml submission file:
    <SubmitterParameter>PPAyoninjectenvvar=1~1</SubmitterParameter>

    Scripts logs into folder with metadata json - could be removed if there
    is a way how to log into RR output.

    """

    def __init__(self):
        self.meta_dir = None
        self.job_id = None
        self.script_path = None
        self.tcp = self.tcp_connect()
        self.job = self._get_job()
        self.job_envs = self._get_job_environments()

    def tcp_connect(self):
        tcp = rr_connect.server_connect(user_name=None)
        tcp.configGetGlobal()
        if tcp.errorMessage():
            print(tcp.errorMessage())
            raise ConnectionError(tcp.errorMessage())
        return tcp

    def inject(self):
        # TODO logging only in RR not to file?
        logs.append("InjectEnvironment starting")
        meta_dir = self._get_metadata_dir()
        self.meta_dir = meta_dir

        if not self.job_envs.get("AYON_RENDER_JOB"):
            logs.append("Not a ayon render job, skipping.")
            return

        self._check_launch_environemnt()

        context = self._get_context()

        logs.append("context {}".format(context))
        executable = self._get_executable()

        logs.append("executable {}".format(executable))

        extracted_env = self._get_environments(executable, context)

        rrEnv_path = self._create_rrEnv(self.script_path, extracted_env)
        print(f"Ayon job environment exported to rrEnv file:\n{rrEnv_path}")
        logs.append(f"InjectEnvironment ending, rrEnv file {rrEnv_path}")

    def _get_metadata_dir(self):
        """Get folder where metadata.json and renders should be produced."""
        new_path = self.job.imageDir

        logs.append(f"_get_metadata_dir::{new_path}")
        return new_path

    def _check_launch_environemnt(self):
        required_envs = ["AYON_SERVER_URL", "AYON_API_KEY", "AYON_EXECUTABLE"]
        missing = []
        for key in required_envs:
            if not os.environ.get(key):
                missing.append(key)

        if missing:
            msg = (
                f"Required environment variable missing: '{','.join(missing)}"
            )
            logs.append(msg)
            raise RuntimeError(msg)

    def _get_context(self):
        envs = self.job_envs
        return {
            "project": envs["AYON_PROJECT_NAME"],
            "folder": envs["AYON_FOLDER_PATH"],
            "task": envs["AYON_TASK_NAME"],
            "app": envs["AYON_APP_NAME"],
            "envgroup": "farm",
        }

    def _get_job(self):
        logs.append("get_jobs")
        parser = argparse.ArgumentParser()
        parser.add_argument("-jid")
        parser.add_argument(
            "filepath",
            help="Where script file with environment will be saved"
        )
        args = parser.parse_args()

        jid = int(args.jid)
        if not self.tcp.jobList_GetInfo(jid):
            msg = "Error jobList_GetInfo: " + self.tcp.errorMessage()
            print(msg)
            raise RuntimeError(msg)
        job = self.tcp.jobs.getJobSend(jid)
        self.tcp.jobs.setPathTargetOS(job.sceneOS)
        self.job_id = jid
        self.script_path = args.filepath

        return job

    def _get_job_environments(self):
        """Gets environments set on job.

        It seems that it is not possible to query "rrEnvList" on job directly,
        it must be parsed from .json document.
        """
        env_list = self.job.customData_Str("rrEnvList")
        envs = {}
        for env in env_list.split("~~~"):
            if "=" in env:
                key, value = env.split("=", 1)
                envs[key] = value

        return envs

    def _get_executable(self):
        # rr_python_utils.cache.get_rr_bin_folder()  # TODO maybe useful
        return os.environ["AYON_EXECUTABLE"]

    def _get_launch_environments(self):
        """Enhances environemnt with required for Ayon to be launched."""
        ayon_environment = {
            "AYON_SERVER_URL": os.environ["AYON_SERVER_URL"],
            "AYON_API_KEY": os.environ["AYON_API_KEY"],
            "AYON_BUNDLE_NAME": self.job_envs["AYON_BUNDLE_NAME"],
        }
        logs.append("Ayon launch environments:: {}".format(ayon_environment))
        environment = os.environ.copy()
        environment.update(ayon_environment)
        return environment

    def _get_shared_env_group(self):
        """Group of workers sharing extracted environments of the job.

        Returns:
            Optional[str]: Group identifier, 'None' when 'AYON_SITE_ID' is not
                set on the worker and the environments are not shared.
        """
        site_id = os.environ.get("AYON_SITE_ID")
        if not site_id:
            return None

        parts = [site_id, getpass.getuser(), platform.system().lower()]
        if self.job_envs.get("AYON_ENV_CACHE_PER_HOST"):
            parts.append(socket.gethostname())
        return ayon_env_cache.get_shared_env_group(*parts)

    def _get_environments(self, executable, context):
        """Get environments extracted by this or another worker of the job."""
        def extract_to(export_path):
            self._extract_environments(executable, context, export_path)

        contents = None
        shared_env_group = self._get_shared_env_group()
        if shared_env_group:
            logs.append("Caching of environment file will be used.")
            export_path = ayon_env_cache.get_env_cache_path(
                self.meta_dir, str(self.job_id), shared_env_group
            )
            if export_path:
                timeout = ayon_env_cache.get_env_cache_timeout(
                    self.job_envs.get("AYON_EXTRACT_ENVIRONMENT_TIMEOUT")
                )
                contents = ayon_env_cache.get_shared_environments(
                    export_path, timeout, extract_to
                )
                logs.append(f"Shared environment file: {export_path}")

        if contents is None:
            # Caching is disabled or the shared cache could not be used,
            # which must not fail the job.
            contents = ayon_env_cache.extract_private_environments(extract_to)
        return contents

    def _extract_environments(self, executable, context, export_path):
        args = [
            executable,
            "--headless",
            "addon",
            "applications",
            "extractenvironments",
            export_path
        ]

        if all(context.values()):
            for key, value in context.items():
                args.extend(["--{}".format(key), value])

        environments = self._get_launch_environments()

        logs.append("Running:: {}".format(args))
        proc = subprocess.Popen(
            args,
            env=environments,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        output, error = proc.communicate()

        if proc.returncode != 0 or not os.path.exists(export_path):
            logs.append("output::{}".format(output))
            logs.append("error::{}".format(error))
            raise RuntimeError(
                "Extract failed with exit code {}: {}".format(
                    proc.returncode, error
                )
            )

    def _create_rrEnv(self, script_path, extracted_env):
        """Create script setting environments the render job executes.

        Args:
            script_path (str): Path the render job executes, its extension
                is replaced by the one of the current OS.
            extracted_env (dict[str, str]): Environments to set.

        Returns:
            str: Path of the created script.
        """
        filter_out = os.environ.get("AYON_FILTER_ENVIRONMENTS")
        filter_envs = set()
        if filter_out:
            filter_envs = set(filter_out.split(";"))

        lines = []
        platform_name = platform.system().lower()
        if platform_name == "windows":
            env_command = "set"
            ext = "bat"
        else:
            env_command = "export"
            ext = "sh"

        platform_deny_name = f"env_denied_{platform_name}"
        platform_deny_list = env_denied_dict[platform_deny_name]
        denied: set[str] = set(platform_deny_list)
        denied.update(env_denied_dict["env_denied_RR"])
        for key, value in extracted_env.items():
            if key in filter_envs:
                continue
            if key in denied:
                continue

            line = f"{env_command} {key}={value}"
            lines.append(line)

        rrenv_path = os.path.normpath(
            f"{os.path.splitext(script_path)[0]}.{ext}"
        )
        # Written aside and moved in place, so a worker of the same job
        # never executes a file another one is just writing
        temp_path = f"{rrenv_path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(temp_path, "w") as fp:
                fp.writelines(s + "\n" for s in lines)
            _replace_file(temp_path, rrenv_path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

        return rrenv_path


def _replace_file(src, dst, attempts=10, delay=0.2):
    """Atomically replace 'dst' with 'src'.

    Windows refuses to replace a file another process has open, e.g. while
    another worker on the same machine executes it, so it is retried.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)


# TODO move to Settings
env_denied_windows: set[str] = {
    "Path",
    "TEMP",
    "TMP",
    # Windows10 (RR-Holger__Elliot)
    "ALLUSERSPROFILE",
    "APPDATA",
    "CommonProgramFiles",
    "CommonProgramFiles(x86)",
    "CommonProgramW6432",
    "COMPUTERNAME",
    "ComSpec",
    "CUDA_CACHE_MAXSIZE",
    "DriverData",
    "FPS_BROWSER_APP_PROFILE_STRING",
    "FPS_BROWSER_USER_PROFILE_STRING",
    "HOMEDRIVE",
    "HOMEPATH",
    "INTEL_DEV_REDIST",
    "LOCALAPPDATA",
    "LOGONSERVER",
    "NUMBER_OF_PROCESSORS",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "ProgramData",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramW6432",
    "PROMPT",
    "PSModulePath",
    "PUBLIC",
    "SESSIONNAME",
    "SystemDrive",
    "SystemRoot",
    "USERDOMAIN",
    "USERDOMAIN_ROAMINGPROFILE",
    "USERNAME",
    "USERPROFILE",
    "windir",
    # Windows11 (RR-Holger__RR-AYON__WIN)
    "OneDrive",
    "OS",
}


env_denied_linux: set[str] = {
    "PATH",
    "TEMP",
    "TMP",
    # Rocky 9.3 (RR-Holger__RR-AYON__LNX)
    "BASH_FUNC_which%%",
    "COLORTERM",
    "CUDA_CACHE_MAXSIZE",
    "DBUS_SESSION_BUS_ADDRESS",
    "DEBUGINFOD_IMA_CERT_PATH",
    "DEBUGINFOD_URLS",
    "DESKTOP_SESSION",
    "DISPLAY",
    "GDK_BACKEND",
    "GDMSESSION",
    "GDM_LANG",
    "GNOME_TERMINAL_SCREEN",
    "GNOME_TERMINAL_SERVICE",
    "HISTCONTROL",
    "HISTSIZE",
    "HOME",
    "HOSTNAME",
    "LANG",
    "LESSOPEN",
    "LOGNAME",
    "LS_COLORS",
    "MAIL",
    "PWD",
    "QT_IM_MODULE",
    "SESSION_MANAGER",
    "SHELL",
    "SHLVL",
    "SSH_AUTH_SOCK",
    "SYSTEMD_EXEC_PID",
    "TERM",
    "USER",
    "USERNAME",
    "VTE_VERSION",
    "WINDOWPATH",
    "XAUTHORITY",
    "XDG_CURRENT_DESKTOP",
    "XDG_DATA_DIRS",
    "XDG_MENU_PREFIX",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_CLASS",
    "XDG_SESSION_DESKTOP",
    "XDG_SESSION_TYPE",
    "XMODIFIERS",
    "_",
    "which_declare",
    # CentOS 7(RR-Holger__dev9)
    "GNOME_DESKTOP_SESSION_ID",
    "GNOME_SHELL_SESSION_MODE",
    "IMSETTINGS_INTEGRATE_DESKTOP",
    "IMSETTINGS_MODULE",
    "INFOPATH",
    "LD_LIBRARY_PATH",
    "MANPATH",
    "PCP_DIR",
    "PKG_CONFIG_PATH",
    "SSH_AGENT_PID",
    "XDG_SEAT",
    "XDG_SESSION_ID",
    "XDG_VTNR",
    # CentOS 8.2(RR-Holger__dev)
    "GJS_DEBUG_OUTPUT",
    "GJS_DEBUG_TOPICS",
    "WAYLAND_DISPLAY",
    # Ubuntu 20 (RR-Holger__test)
    "CLUTTER_IM_MODULE",
    "GPG_AGENT_INFO",
    "GTK_IM_MODULE",
    "GTK_MODULES",
    "IM_CONFIG_PHASE",
    "INVOCATION_ID",
    "JOURNAL_STREAM",
    "LC_ADDRESS",
    "LC_IDENTIFICATION",
    "LC_MEASUREMENT",
    "LC_MONETARY",
    "LC_NAME",
    "LC_NUMERIC",
    "LC_PAPER",
    "LC_TELEPHONE",
    "LC_TIME",
    "LESSCLOSE",
    "MANAGERPID",
    "QT4_IM_MODULE",
    "QT_ACCESSIBILITY",
    "XDG_CONFIG_DIRS",
}


env_denied_darwin: set[str] = {
    "PATH",
    "TEMP",
    "TMP",
    # Big Sur 11.6 (RR-Holger__Grisu)
    "TMPDIR",
    "__CFBundleIdentifier",
    "XPC_FLAGS",
    "XPC_SERVICE_NAME",
    "SSH_AUTH_SOCK",
    "TERM",
    "TERM_PROGRAM",
    "TERM_PROGRAM_VERSION",
    "TERM_SESSION_ID",
    "SHELL",
    "HOME",
    "LOGNAME",
    "USER",
    "SHLVL",
    "PWD",
    "OLDPWD",
    "HOMEBREW_PREFIX",
    "HOMEBREW_CELLAR",
    "HOMEBREW_REPOSITORY",
    "INFOPATH",
    "PYENV_SHELL",
    "LC_CTYPE",
    "_",
    # Sequonia 15.5 (RR-Holger__Grisu)
    "LaunchInstanceID",
    "SECURITYSESSIONID",
}


env_denied_RR: set[str] = {
    "rrExeVer",
    "rrExeVerMajor",
    "rrExeVerMinor",
    "rrExeVerMinorRevision",
    "rrExeVerMinorRevision_NP",
    "rrExeVerMajorMinor",
    "rrExeOS",
    "rrExeBaseDir",
    "rrExeOSversion",
    "rrExeVersionFull",
    "rrExeVersionMinReq",
    "rrExeVersionMajor",
    "rrExeVersionMinorFull",
    "rrBaseAppPath",
    "rrJobRenderapp",
    "rrJobRenderer",
    "rrJobVer",
    "rrJobVerMajor",
    "rrJobVerMinor",
    "rrJobVerMajorMinor",
    "rrJobVerMinorRevision",
    "rrJobVerMinorRevision_NP",
    "rrJobRendererVersion",
    "rrJobRendererVersionMajor",
    "rrJobProject",
    "rrJobUser",
    "rrJobType",
    "rrJobTiled",
    "rrJobCustomScene",
    "rrJobCustomSequence",
    "rrJobCustomShot",
    "rrJobCustomVersion",
    "rrJobSceneOS",
    "rrJobVersion",
    "rrJobVersionFull",
    "rrJobVersionMajor",
    "rrJobVersionMinorFull",
    "rrClientName",
    "rrClientCores",
    "rrClientCoresPhysical",
    "rrClientCoresUsed",
    "rrClientRamMaxAllowed",
    "rrClientRamAvail",
    "rrClientRunMode",
    "GPUactive",
    "GpuListC",
    "GPUsInstalledList",
    "rrClientBit",
    "rrClientRenderInstance",
    "rrClientThreadID",
    "rrClientThreadIDstr",
    "rrClientGroups",
    "cfgLicPool",
    "cfgPreset",
    "rrOS",
    "RR_ROOT",
    "rrBin",
    "rrPlugins",
    "rrPluginsNoOS",
    "rrPrefs",
    "rrSharedExeDir",
    "rrLocalTemp",
    "TEMP",
    "TMP",
    "TMPDIR",
    "rrLocalRoot",
    "rrLocalExeDir",
    "rrLocalPrefs",
    "rrLocalPlugins",
}

env_denied_allOS = (
    env_denied_windows | env_denied_linux | env_denied_darwin | env_denied_RR
)

env_denied_dict = {
    "env_denied_windows": env_denied_windows,
    "env_denied_linux": env_denied_linux,
    "env_denied_darwin": env_denied_darwin,
    "env_denied_RR": env_denied_RR,
}


if __name__ == "__main__":
    try:
        tmpdir = None
        injector = InjectEnvironment()

        injector.inject()
        tmpdir = injector.meta_dir
    except Exception as exp:
        msg = f"Error happened::{str(exp)}"
        jobsApply = []
        jobsApply.append(injector.job.ID)
        if not injector.tcp.jobSendCommand(
            jobsApply, rrJob._LogMessage.lDisable, 0
        ):
            print("Error jobSendCommand: " + injector.tcp.errorMessage())
        raise Exception(msg) or sys.exit()

    finally:
        if tmpdir is None:
            temp_file = tempfile.NamedTemporaryFile(delete=False)
            log_path = temp_file.name
        else:
            log_path = os.path.join(tmpdir, "log.txt")

        print(f"Creating log at::{log_path}")
        with open(log_path, "a") as fp:
            fp.writelines(s.replace("\\r\\n", "\n") + "\n" for s in logs)
