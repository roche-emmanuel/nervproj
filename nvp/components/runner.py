"""Collection of admin utility functions"""

import copy
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from nvp.nvp_component import NVPComponent
from nvp.nvp_context import NVPContext
from nvp.nvp_project import NVPProject

logger = logging.getLogger(__name__)


def register_component(ctx: NVPContext):
    """Register this component in the given context"""
    comp = ScriptRunner(ctx)
    ctx.register_component("runner", comp)


class TeeFile:
    """Minimal file-like object writing everything it receives in multiple files"""

    def __init__(self, *files):
        self.files = files

    def write(self, content):
        """Write the content in all the files"""
        for fobj in self.files:
            fobj.write(content)

    def flush(self):
        """Flush all the files"""
        for fobj in self.files:
            fobj.flush()


class ScriptRunner(NVPComponent):
    """ScriptRunner component used to run scripts commands on the sub projects"""

    def __init__(self, ctx: NVPContext):
        """Script runner constructor"""
        NVPComponent.__init__(self, ctx)

        self.scripts = ctx.get_config().get("scripts", {})

        # Names of the scripts (with "cmds") currently running: used to detect recursive calls.
        self.script_stack = []

        # Log files opened by the scripts (with "cmds") currently running: the commands executed
        # by a script sequence write their outputs in the log file of that sequence (if any),
        # in addition to their own log file if they have one.
        self.log_stack = []

        # Also extend the parser:
        ctx.define_subparsers("main", {"run": None})
        psr = ctx.get_parser("main.run")
        psr.add_argument("script_name", type=str, default="run", help="Name of the script to execute")
        psr.add_argument(
            "--show-help",
            dest="show_script_help",
            action="store_true",
            help="Display the help from the script command itself",
        )

    def process_command(self, cmd):
        """Check if this component can process the given command"""

        if cmd == "run":
            proj = self.ctx.get_current_project()
            sname = self.get_param("script_name")
            script_args = self.ctx.get_additional_args()
            rcode = self.run_script(sname, proj, script_args)
            # Exit with the underlying exit code:
            sys.exit(rcode)

        return False

    def list_scripts(self):
        """List of all available scripts"""
        # logger.info("Should list all the available scripts here.")
        snames = []

        projs = self.ctx.get_projects()
        for proj in projs:
            snames += proj.get_script_names()

        snames += list(self.scripts.keys())

        snames = list(set(snames))
        snames.sort()

        print("List of available NVP scripts:")
        for sname in snames:
            print(f"- {sname}")

    def has_script(self, script_name):
        """Check if a given script name is available."""
        projs = self.ctx.get_projects()
        for proj in projs:
            desc = proj.get_script(script_name)
            if desc is not None:
                return True

        desc = self.scripts.get(script_name, None)
        return desc is not None

    def get_script_parameters(self):
        """Retrieve all the script parameters"""
        projs = self.ctx.get_projects()
        sparams = {}
        for proj in projs:
            params = proj.get_script_parameters()
            for pname, pval in params.items():
                if pname in sparams and sparams[pname] != pval:
                    logger.warning(
                        "Overriding script parameter %s: %s => %s",
                        pname,
                        sparams[pname],
                        pval,
                    )
                sparams[pname] = pval
        return sparams

    def get_script_desc(self, script_name: str, proj: NVPProject | None):
        """Retrieve a script desc by name"""
        desc = None
        if proj is not None:
            desc = proj.get_script(script_name)

        if desc is None:
            # Then search in all projects:
            projs = self.ctx.get_projects()
            for proj in projs:
                desc = proj.get_script(script_name)
                if desc is not None:
                    break

        if desc is None:
            desc = self.scripts.get(script_name, None)

        if desc is not None and "inherit" in desc:
            # Inherit the given script:
            ihname = desc["inherit"]
            pdesc = self.get_script_desc(ihname, proj)
            for key, val in pdesc.items():
                if key not in desc:
                    desc[key] = val

        return desc

    def run_script(self, script_name: str, proj: NVPProject | None, script_args):
        """Run a given script given by name on a given project"""
        desc = self.get_script_desc(script_name, proj)
        return self.run_script_desc(desc, script_name, proj, script_args)

    def fill_placeholders(self, content, hlocs):
        """Re-implementation of fill_placeholders to handle processing of tool paths"""
        content = super().fill_placeholders(content, hlocs)

        # Also find if we have any mention of a tool path or tool dir in there:
        pat = re.compile(r"\$\[([^:]+):([a-z]+)\]")
        tools = self.get_component("tools")
        match = pat.search(content)
        while match is not None:

            # Get the source match:
            match_str = match.group(0)

            # get the request type:
            req_type = match.group(1)

            # Get the tool name:
            tool_name = match.group(2)

            # Compute the replacement:
            match req_type:
                case "TOOL_PATH":
                    replacement = tools.get_tool_path(tool_name)
                case "TOOL_DIR":
                    replacement = tools.get_tool_dir(tool_name)
                case "TOOL_ROOT_DIR":
                    replacement = tools.get_tool_root_dir(tool_name)
                case _:
                    self.throw("Invalid replacement request type: %s", req_type)

            # Replace in the string:
            logger.info("Replacing '%s' with '%s'", match_str, replacement)
            content = content.replace(match_str, replacement)

            match = pat.search(content)

        return content

    def run_script_desc(self, desc, script_name: str, proj: NVPProject | None, script_args=None):
        """Run a given script desc on a given project"""

        if desc is None:
            logger.warning("No script named %s found", script_name)
            return 1

        # If the desc contains a "script" entry, then we should retrive the corresponding script and
        # extend it with the settings we have in the current desc:
        if "script" in desc:
            sname = desc["script"]

            # We should not have both "script" and "cmd" entries:
            self.check("cmd" not in desc, "Should not have cmd here")
            self.check("cmd.windows" not in desc, "Should not have cmd.windows here")
            self.check("cmd.linux" not in desc, "Should not have cmd.linux here")

            # Retrieve the curresponding script desc:
            # The name of the script will be the first word, and the
            # following words should be considered additional command line arguments:
            words = sname.split()
            sname = words.pop(0)
            args = " ".join(words) if len(words) > 0 else None

            desc2 = self.get_script_desc(sname, proj)

            if desc2 is None:
                logger.warning("No script named %s found", sname)
                return 1

            # We should adapt the subscript desc and then run it:
            desc2 = copy.deepcopy(desc2)

            for key, val in desc.items():
                if key in ["script"]:
                    # We do not override that entry.
                    continue

                desc2[key] = val

            # If desc2 is a script call then we append the args to the script,
            # otherwise we append to the cmd entry:
            if args is not None:
                if "script" in desc2:
                    desc2["script"] += f" {args}"
                elif "cmds" in desc2:
                    self.throw("Cannot append arguments '%s' to script '%s': it runs multiple commands.", args, sname)
                else:
                    for key in ["cmd", f"cmd.{self.platform}"]:
                        if key in desc2:
                            desc2[key] += f" {args}"

            # Finally we run that script and return:
            return self.run_script_desc(desc2, sname, proj, script_args)

        # If the script contains a list of commands, then we run them in sequence:
        if "cmds" in desc:
            return self.run_script_sequence(desc, script_name, proj, script_args)

        return self.run_command_desc(desc, script_name, proj, script_args)

    def get_base_placeholders(self, desc, script_name: str, proj: NVPProject | None):
        """Build the placeholders available in a script desc (project dirs, script 'vars', etc.)"""

        # Add all the known projects root dirs:
        hlocs = self.ctx.get_known_vars()

        # Note the project root dir below might still be None:
        hlocs["${PROJECT_ROOT_DIR}"] = proj.get_root_dir() if proj is not None else self.ctx.get_root_dir()
        hlocs["${NVP_ROOT_DIR}"] = self.ctx.get_root_dir()
        hlocs["${SCRIPT_NAME}"] = script_name
        hlocs["${EXE_SUFFIX}"] = ".exe" if self.platform == "windows" else ""
        hlocs["${HOME}"] = str(Path.home()).replace("\\", "/")

        if "vars" in desc:
            for k, v in desc["vars"].items():
                hlocs["${" + k + "}"] = self.fill_placeholders(v, hlocs)

        return hlocs

    def add_param_placeholders(self, hlocs, desc):
        """Add the script parameters (global and from the script 'params') to the placeholders"""
        sparams = self.get_script_parameters()
        # logger.info("Using script parameters: %s", sparams)
        for pname, pvalue in sparams.items():
            hlocs[f"${{{pname}}}"] = self.fill_placeholders(pvalue, hlocs)

        if "params" in desc:
            params = desc["params"]
            for pname, pvalue in params.items():
                hlocs[f"${{{pname}}}"] = self.fill_placeholders(pvalue, hlocs)

    def split_command(self, cmd: str):
        """Split a command string into a list of arguments, honoring the quotes."""
        if self.is_windows:
            # Keep the backslashes of the windows paths:
            cmd = cmd.replace("\\", "\\\\")
        return shlex.split(cmd)

    def merge_desc(self, base, overrides):
        """Return a copy of a script desc where the overrides are applied.

        The entries that are dicts in both descs (eg. 'vars', 'env_vars') are merged, the other ones are replaced."""
        res = copy.deepcopy(base)
        for key, val in overrides.items():
            if isinstance(val, dict) and isinstance(res.get(key), dict):
                res[key].update(copy.deepcopy(val))
            else:
                res[key] = copy.deepcopy(val)
        return res

    def is_cmd_key(self, key):
        """Check if a given script desc key is a 'cmd' entry (eg. 'cmd', 'cmd.windows', 'cmd.myhost')"""
        return key == "cmd" or key.startswith("cmd.")

    def run_script_sequence(self, desc, script_name: str, proj: NVPProject | None, script_args=None):
        """Run the commands listed in the 'cmds' entry of a script desc, one after the other.

        The sequence stops on the first command that fails, and that command return code is returned.

        Each entry in 'cmds' is either a command (string or list of arguments), or a dict with a 'cmd' entry
        and the settings overriding the ones of the script for that command only.
        A command starting with 'nvp' runs the corresponding nvp script/command.

        The duration of each command and of the whole sequence is logged."""

        cmds = desc["cmds"]
        self.check(
            not any(self.is_cmd_key(key) for key in desc), "Script '%s' cannot have both 'cmd' and 'cmds'.", script_name
        )
        self.check(
            isinstance(cmds, list) and len(cmds) > 0, "Script '%s': 'cmds' should be a non-empty list.", script_name
        )
        self.check(
            not desc.get("auto_restart", False),
            "Script '%s': 'auto_restart' is not supported with 'cmds'.",
            script_name,
        )
        self.check(
            not script_args,
            "Script '%s' runs multiple commands and doesn't support additional arguments (got %s).",
            script_name,
            script_args,
        )

        # Normalize the entries:
        entries = []
        for idx, entry in enumerate(cmds):
            if isinstance(entry, (str, list)):
                entry = {"cmd": entry}

            self.check(isinstance(entry, dict), "Script '%s': invalid entry #%d in 'cmds'.", script_name, idx + 1)
            self.check(
                any(self.is_cmd_key(key) for key in entry),
                "Script '%s': missing 'cmd' in entry #%d.",
                script_name,
                idx + 1,
            )
            entries.append(entry)

        # Settings that apply to the sequence as a whole, and not to each command:
        seq_keys = ("cmds", "log_file", "lock_file", "auto_restart", "restart_delay")
        base_desc = {key: val for key, val in desc.items() if key not in seq_keys}

        num = len(entries)

        if self.get_param("show_script_help", False):
            logger.info("Script '%s' runs %d commands in sequence:", script_name, num)
            for idx, entry in enumerate(entries):
                logger.info("%d. %s", idx + 1, self.ctx.resolve_object(self.merge_desc(base_desc, entry), "cmd"))
            return 0

        self.check(script_name not in self.script_stack, "Recursive call of script '%s'.", script_name)

        hlocs = self.get_base_placeholders(desc, script_name, proj)
        self.add_param_placeholders(hlocs, desc)

        lockfile = None
        if "lock_file" in desc:
            lockfile = self.fill_placeholders(desc["lock_file"], hlocs)
            self.make_folder(self.get_parent_folder(lockfile))

            if self.file_exists(lockfile):
                logger.warning("'%s' prevented: lock file exists (%s). ", script_name, lockfile)
                return 1

            Path(lockfile).touch()

        logfile = None
        rcode = 0
        self.script_stack.append(script_name)

        try:
            if "log_file" in desc:
                logfile = self.open_log_file(self.fill_placeholders(desc["log_file"], hlocs))

                # If we are inside another sequence, the outer log file also gets our outputs:
                outer = self.log_stack[-1] if len(self.log_stack) > 0 else None
                self.log_stack.append(TeeFile(logfile, outer) if outer is not None else logfile)

            seq_start = time.time()
            for idx, entry in enumerate(entries):
                cmd_start = time.time()
                rcode = self.run_sequence_entry(self.merge_desc(base_desc, entry), entry, script_name, proj, idx, num)
                self.info(
                    "Script '%s': command %d/%d took %s.",
                    script_name,
                    idx + 1,
                    num,
                    self.format_duration(time.time() - cmd_start),
                )

                if rcode is None or rcode != 0:
                    rcode = rcode or 1
                    logger.error(
                        "Script '%s': command %d/%d failed (rcode=%s), aborting the sequence.",
                        script_name,
                        idx + 1,
                        num,
                        rcode,
                    )
                    break

            self.info(
                "Script '%s': sequence took %s.",
                script_name,
                self.format_duration(time.time() - seq_start),
            )
        finally:
            self.script_stack.pop()

            if logfile is not None:
                self.log_stack.pop()
                logfile.close()

            if lockfile is not None:
                self.remove_file(lockfile)

        return rcode

    def run_sequence_entry(self, desc, entry, script_name: str, proj: NVPProject | None, idx, num):
        """Run one command of a script sequence.

        'desc' contains the settings of the script updated with the ones from the command 'entry'."""

        cmd = self.ctx.resolve_object(desc, "cmd")
        if cmd is None:
            logger.info("[%s] (%d/%d) No command for this platform, skipping.", script_name, idx + 1, num)
            return 0

        words = cmd if isinstance(cmd, list) else cmd.split()
        self.check(len(words) > 0, "Script '%s': empty command in entry #%d.", script_name, idx + 1)

        # Header displayed (console + log file) just before running the command:
        header = f"Running command {idx + 1}/{num}:"

        if words[0] != "nvp":
            return self.run_command_desc(desc, script_name, proj, shell_split=True, header=header)

        # This is a call to nvp: fill the placeholders and split the arguments.
        hlocs = self.get_base_placeholders(desc, script_name, proj)
        self.add_param_placeholders(hlocs, desc)

        if isinstance(cmd, str):
            words = self.split_command(self.fill_placeholders(cmd, hlocs))
        else:
            words = [self.fill_placeholders(elem, hlocs) for elem in cmd]

        args = words[1:]

        # Note: for the nvp commands the header is displayed here, the command content is the nvp call itself:
        text = f"{header} '{self.format_command(words)}'"
        logger.info(text)
        if len(self.log_stack) > 0:
            self.log_stack[-1].write(text + "\n")
            self.log_stack[-1].flush()

        if len(args) > 0 and self.has_script(args[0]):
            # Run that script directly. It uses its own settings, only updated with the overrides
            # from the entry itself (the settings of the parent script are not forwarded):
            sname = args[0]
            self.check(sname not in self.script_stack, "Recursive call of script '%s' from '%s'.", sname, script_name)

            sdesc = self.get_script_desc(sname, proj)
            overrides = {key: val for key, val in entry.items() if not self.is_cmd_key(key)}
            if len(overrides) > 0:
                sdesc = self.merge_desc(sdesc, overrides)

            return self.run_script_desc(sdesc, sname, proj, args[1:] or None)

        # This is not a script, so we run the nvp command line directly as a regular command:
        py_path = self.get_component("tools").get_tool_path("python")
        cmd_desc = {key: val for key, val in desc.items() if not self.is_cmd_key(key)}
        cmd_desc["cmd"] = [py_path, self.get_path(self.ctx.get_root_dir(), "cli.py")] + args
        return self.run_command_desc(cmd_desc, script_name, proj)

    def open_log_file(self, filename):
        """Open a log file for writing, creating its parent folder first if needed"""
        folder = self.get_parent_folder(filename)
        if folder != "":
            self.make_folder(folder)
        return open(filename, "w", encoding="utf-8")

    def format_command(self, cmd):
        """Convert a list of command arguments into a string for display (arguments with spaces are quoted)"""
        return subprocess.list2cmdline(cmd)

    def format_duration(self, duration):
        """Format a duration in seconds for display"""
        if duration < 60:
            return f"{duration:.2f} secs"
        minutes, secs = divmod(duration, 60)
        if minutes < 60:
            return f"{int(minutes)}m {secs:.0f}s"
        hours, minutes = divmod(int(minutes), 60)
        return f"{hours}h {minutes}m {secs:.0f}s"

    def run_command_desc(
        self, desc, script_name: str, proj: NVPProject | None, script_args=None, shell_split=False, header=None
    ):
        """Run the command of a given script desc.

        The PATH is restored when the command is done, so that a script sequence doesn't leak the
        settings of one command into the next ones.
        If shell_split is True, a 'cmd' string is split honoring the quotes (instead of on each space).
        If a header is provided, it is displayed with the final command, in the console and the log file."""
        saved_path = os.environ.get("PATH")
        try:
            return self._run_command_desc(desc, script_name, proj, script_args, shell_split, header)
        finally:
            if saved_path is not None:
                os.environ["PATH"] = saved_path

    def _run_command_desc(self, desc, script_name: str, proj: NVPProject | None, script_args, shell_split, header):
        """Implementation of run_command_desc"""

        cmd = self.ctx.resolve_object(desc, "cmd")
        self.check(cmd is not None, "No command defined for script '%s'.", script_name)

        hlocs = self.get_base_placeholders(desc, script_name, proj)

        # check if we should use python in this command:
        tools = self.get_component("tools")
        env_name = desc.get("custom_python_env", None)
        pdesc = tools.get_tool_desc("python")
        additional_paths = []
        if env_name is not None:
            # Get the environment dir:
            pyenv = self.get_component("pyenvs")

            env_dir = pyenv.get_py_env_dir(env_name)

            pyenv_dir = self.get_path(env_dir, env_name)

            # Check if the pyenv already exist, and otherwise we automatically create it here:
            if not self.dir_exists(pyenv_dir):
                logger.info("Creating python env %s...", env_name)
                pyenv.setup_py_env(env_name)

            py_path = self.get_path(pyenv_dir, pdesc["sub_path"])

            hlocs["${PYTHON_DIR}"] = self.get_parent_folder(py_path)
            additional_paths.append(self.get_parent_folder(py_path))
        else:
            # use the default python path:
            pyenv_dir = pdesc["base_path"]
            py_path = tools.get_tool_path("python")

        hlocs["${PYTHON}"] = py_path
        hlocs["${PY_ENV_DIR}"] = pyenv_dir
        hlocs["${NVP}"] = f"{py_path} {self.ctx.get_root_dir()}/cli.py"

        if tools.has_tool("ninja"):
            hlocs["${NINJA}"] = tools.get_tool_path("ninja")

        if tools.has_tool("gn"):
            hlocs["${GN}"] = tools.get_tool_path("gn")

        if "nodejs_env" in desc:
            nodejs = self.get_component("nodejs")
            env_name = desc["nodejs_env"]
            env_dir = nodejs.get_env_dir(env_name)
            node_root_dir = self.get_path(env_dir, env_name)
            hlocs["${NODE_ENV_DIR}"] = node_root_dir
            node_path = nodejs.get_node_path(env_name)
            hlocs["${NODE}"] = node_path
            hlocs["${NPM}"] = f"{node_path} {node_root_dir}/node_modules/npm/bin/npm-cli.js"

        self.add_param_placeholders(hlocs, desc)

        if isinstance(cmd, str):
            cmd = self.fill_placeholders(cmd, hlocs)
            cmd = self.split_command(cmd) if shell_split else cmd.split(" ")
        else:
            cmd = [self.fill_placeholders(elem, hlocs) for elem in cmd]

        cmd = [el for el in cmd if el != ""]

        cwd = desc.get("cwd", None)
        if cwd is None:
            # If no CWD is provided we should use the current HOME folder as default:
            # Update: actually we really need to use get_cwd() or None here.
            # Otherwise some commands (like "nvp git commit") will not work.
            cwd = self.get_cwd()

            # cwd = self.ctx.get_home_dir()

        cwd = self.fill_placeholders(cwd, hlocs)

        env = os.environ.copy()

        key = f"{self.platform}_env_vars"
        env_dict = desc[key] if key in desc else desc.get("env_vars", None)

        # check if we have a system specific env_var list and use it instead in that case:
        pname = self.get_hostname().lower()
        key = f"{pname}.env_vars"
        if key in desc:
            env_dict = desc[key]

        if env_dict is not None:
            for key, val in env_dict.items():

                env[key] = self.fill_placeholders(val, hlocs)

        sep = ";" if self.is_windows else ":"

        if len(additional_paths) > 0:
            # Add the additional paths:
            val = sep.join(additional_paths)
            os.environ["PATH"] = self.fill_placeholders(val, hlocs) + sep + os.environ["PATH"]
            env["PATH"] = os.environ["PATH"]

        def add_env_paths(key):
            if key in desc:
                val = desc[key].replace(";", sep)
                os.environ["PATH"] = self.fill_placeholders(val, hlocs) + sep + os.environ["PATH"]
                env["PATH"] = os.environ["PATH"]

        add_env_paths("env_paths")
        add_env_paths(f"{self.platform}_env_paths")
        add_env_paths(f"{pname}.env_paths")

        if "python_path" in desc:
            elems = desc["python_path"]
            elems = [self.fill_placeholders(el, hlocs).replace("\\", "/") for el in elems]
            sep = ";" if self.is_windows else ":"
            pypath = sep.join(elems)
            logger.debug("Using pythonpath: %s", pypath)
            env = env or os.environ.copy()
            env["PYTHONPATH"] = pypath

        # If we have an environment created, we should ensure that we set the PWD correctly:
        if env is not None and cwd is not None:
            env["PWD"] = cwd

        # Check if we have additional args to pass to the command:
        # Manually collect the additional args: (same results as above)
        # idx = sys.argv.index(script_name)
        # args = sys.argv[idx+1:]
        if script_args is not None and len(script_args) > 0:
            cmd += script_args

        if self.get_param("show_script_help", False):
            cmd += ["--help"]

        logfile = None
        own_logfile = None
        if "log_file" in desc:
            filename = self.fill_placeholders(desc["log_file"], hlocs)
            own_logfile = self.open_log_file(filename)
            logfile = own_logfile

        if len(self.log_stack) > 0:
            # Also write the outputs in the log file of the script sequence we are running in:
            shared = self.log_stack[-1]
            logfile = TeeFile(own_logfile, shared) if own_logfile is not None else shared

        lockfile = None
        if "lock_file" in desc:
            lockfile = self.fill_placeholders(desc["lock_file"], hlocs)
            folder = self.get_parent_folder(lockfile)
            self.make_folder(folder)

        if lockfile is not None and self.file_exists(lockfile):
            logger.warning("'%s' prevented: lock file exists (%s). ", script_name, lockfile)
            return 1

        # Create the lockfile otherwise if applicable:
        if lockfile is not None:
            Path(lockfile).touch()

        # Execute that command:
        logger.debug("Executing script command: %s (cwd=%s)", cmd, cwd)

        if header is not None:
            text = f"{header} '{self.format_command(cmd)}'"
            logger.info(text)
            if logfile is not None:
                logfile.write(text + "\n")
                logfile.flush()

        auto_restart = desc.get("auto_restart", False)
        notify = self.config.get("notify_script_errors", True)
        encoding = desc.get("output_encoding", "utf-8")

        # Override notify level if applicable for this script:
        if "notify" in desc:
            notify = desc["notify"]

        while True:
            try:
                success, rcode, outputs = self.execute(cmd, cwd=cwd, env=env, outfile=logfile, encoding=encoding)
            except Exception:
                logger.error("Exception trying to execute '%s' in cwd='%s'", cmd, cwd)
                return 1

            if not success:
                outs = "".join(outputs)
                logger.error(
                    "Error occured in script command:\ncmd=%s\ncwd=%s\nreturn code=%s\nlastest outputs:\n%s",
                    cmd,
                    cwd,
                    rcode or "None",
                    outs,
                )

            if not success and notify:
                # And exception occured in the sub process, so we should send a notification:
                msg = ":warning: **WARNING:** an exception occured in the following command:\n"
                msg += f"{cmd}\n"
                msg += f"cwd={cwd}\n\n"
                msg += "=> Check the logs for details."

                rchat = self.get_component("rchat")
                rchat.send_message(msg, channel="problem-reports")

                msg = '<p style="color: #fd0202;">**WARNING:** an exception occured in the following command:</p>'
                msg += f"<p><em>{cmd}</em></p>"
                msg += f"<p>cwd={cwd}</p>"
                msg += "<p >=> Check the logs for details.</p>"

                email = self.get_component("email")
                email.send_message("[NervProj] Exception notification", msg)

            restart_requested = auto_restart

            restart_file = self.get_path(cwd, "nvp_restart_requested")
            if self.file_exists(restart_file):
                self.remove_file(restart_file)
                restart_requested = True
                logger.info("Process restart requested for %s.", script_name)

            if not success and auto_restart:
                logger.info("Process failed, auto restart requested for %s.", script_name)
                restart_requested = True

            if not restart_requested:
                break

            # Check if we have a restart delay:
            delay = desc.get("restart_delay", 60)
            if delay is not None:
                logger.info("Waiting %s seconds to restart process...", delay)
                time.sleep(delay)

            logger.info("Restarting %s...", script_name)

        if own_logfile is not None:
            own_logfile.close()

        # Remove the lock file if any:
        if lockfile is not None:
            self.remove_file(lockfile)

        if rcode != 0:
            logger.error("NVP runner ending with rcode=%d", rcode)

        return rcode
