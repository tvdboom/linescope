"""LineScope.

Author: Mavs
Description: Check runnable examples and matching notebook workloads.

"""

import ast
from functools import partial
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import threading
import tracemalloc
from types import ModuleType, SimpleNamespace

import pytest

from linescope import Session
from linescope.ai.agents import agent_command
from linescope.enums import SessionState
from linescope.source import build_navigation

REPO_ROOT = Path(__file__).resolve().parents[1]


def _copy_example_project(tmp_path: Path, script: str, report: str) -> Path:
    """Stage an example with its project-level profiling settings.

    Keep generated reports and TOML defaults inside the test's owned directory.

    Parameters
    ----------
    tmp_path : [Path]
        Isolated project directory supplied by pytest.

    script : str
        Runnable example filename copied into the isolated project.

    report : str
        Project-relative HTML destination used by automatic report display.

    Returns
    -------
    [Path]
        Staged script with any required sample package beside it.

    """
    script_path = tmp_path / script
    shutil.copyfile(REPO_ROOT / "examples" / script, script_path)
    if script == "package_example.py":
        shutil.copytree(REPO_ROOT / "examples/sample_package", tmp_path / "sample_package")
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.linescope]\nbackend = "trace"\noutput = {json.dumps(report)}\n',
        encoding="utf-8",
    )
    return script_path


@pytest.mark.parametrize(
    ("script", "report"),
    [
        ("script_example.py", "linescope.html"),
        ("package_example.py", "package.html"),
    ],
)
def test_examples_save_reports_with_trace_and_controlled_memory(
    tmp_path,
    script,
    report,
):
    """Save example reports with Trace and controlled memory collection.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    script_path = _copy_example_project(tmp_path, script, report)
    launcher = (
        "import pathlib, runpy, sys, webbrowser\n"
        "script_path = sys.argv[1]\n"
        "import linescope.memory as memory_module\n"
        "class DemoMemoryCollector:\n"
        "    def __init__(self, *args): pass\n"
        "    def start(self): pass\n"
        "    def stop(self): pass\n"
        "    def stop_tracing(self): pass\n"
        "    def finish_allocations(self): pass\n"
        "    def allocations(self): return {}, []\n"
        "    def snapshot(self): return {}, [], [], False\n"
        "memory_module.ProcessMemoryCollector = DemoMemoryCollector\n"
        "sys.path.insert(0, str(pathlib.Path(script_path).parent))\n"
        "webbrowser.open = lambda *args, **kwargs: True\n"
        "sys.argv = [script_path]\n"
        "runpy.run_path(script_path, run_name='__main__')\n"
        "assert 'linescope.backends.scalene' not in sys.modules\n"
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            launcher,
            str(script_path),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    if script == "script_example.py":
        assert completed.stdout == ""
    else:
        assert completed.stdout.strip()
    html = (tmp_path / report).read_text(encoding="utf-8")
    assert "</html>" in html
    assert "trace" in html
    assert script in html


@pytest.mark.parametrize(
    ("script", "report"),
    [
        ("script_example.py", "linescope.html"),
        ("package_example.py", "package.html"),
    ],
)
def test_demos_run_with_trace_and_memory(tmp_path, script, report):
    """Run demos with Trace and verify driver memory and line measurements.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    script_path = _copy_example_project(tmp_path, script, report)
    source = rf"""
import ast, json, os, pathlib, re, runpy, sys, threading, tracemalloc, webbrowser
os.chdir({str(tmp_path)!r})
webbrowser.open = lambda *args, **kwargs: True
sys.path.insert(0, {str(tmp_path)!r})
previous_trace = sys.gettrace()
previous_memory_trace = tracemalloc.is_tracing()
runpy.run_path({str(script_path)!r}, run_name='__main__')
assert sys.gettrace() is previous_trace
assert tracemalloc.is_tracing() is previous_memory_trace
assert not any(thread.name == 'linescope-ram' for thread in threading.enumerate())
assert 'linescope.backends.scalene' not in sys.modules
html = pathlib.Path({report!r}).read_text(encoding='utf-8')
raw_rows = re.findall(
    r'<tr[^>]*class="[^"]*\bsource-row\b[^"]*"([^>]*)>(.*?)</tr>',
    html,
    flags=re.DOTALL,
)
rows = [
    (attributes['data-line'], attributes['data-time'], attributes['data-memory'], cells)
    for raw_attributes, cells in raw_rows
    for attributes in [dict(re.findall(r'([a-z-]+)="([^"]*)"', raw_attributes))]
]
timed_lines = {{int(number) for number, duration, _, _ in rows if duration and int(duration) > 0}}
functions = ast.parse(pathlib.Path({str(script_path)!r}).read_text())
timed_functions = [
    node.name for node in functions.body
    if isinstance(node, ast.FunctionDef)
    and any(node.lineno <= number <= node.end_lineno for number in timed_lines)
]
memory_rows = [
    re.findall(r'<td class="metric">(.*?)</td>', cells)
    for _, _, delta, cells in rows if delta and int(delta) > 0
]
print(json.dumps({{
    'sampled': 'Sampled estimates of Python line time' in html,
    'hits': 'data-sort="hits"' in html,
    'memory': 'Mem Change' in html,
    'memory_order': 'data-sort="memory"' in html,
    'timed_functions': timed_functions,
    'timed': bool(timed_lines),
    'package_sources': '__main__.py' in html and 'helpers.py' in html,
    'memory_values': any(cells[3] != chr(8212) and cells[4] != chr(8212) for cells in memory_rows),
}}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", source],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout.splitlines()[-1])
    assert not result["sampled"]
    assert result["hits"]
    assert result["memory"]
    assert result["memory_order"]
    if script == "package_example.py":
        assert result["timed"]
        assert result["package_sources"]
    else:
        assert result["memory_values"]
    if script == "script_example.py":
        assert {
            "generate_csv",
            "load_readings",
            "group_readings",
            "rolling_slow",
            "rolling_fast",
            "analyze",
        } <= set(result["timed_functions"])


def test_script_demo_regenerates_report_before_serving_codex(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Replace a stale demo with the current interface before serving it.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Restore the working directory, trace factory, and viewer substitution.

    tmp_path : Path
        Isolated project cache containing an older report to replace.

    """
    demo = runpy.run_path(str(REPO_ROOT / "examples/script_example.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        demo["main"].__globals__, "profile", partial(Session, backend="trace", notebooks=False)
    )
    report = tmp_path / ".cache" / "linescope-demo.html"
    report.parent.mkdir()
    report.write_text("stale-demo-interface", encoding="utf-8")
    previous_trace = sys.gettrace()
    previous_memory_trace = tracemalloc.is_tracing()
    served = []

    def capture(path: Path, *, agent_command: tuple[str, ...]):
        """Check the new report after profiling resources have been released.

        Parameters
        ----------
        path : Path
            Newly saved report passed to the local viewer.

        agent_command : tuple[str, ...]
            Exact native agent preset chosen by the demo owner.

        """
        assert sys.gettrace() is previous_trace
        assert tracemalloc.is_tracing() is previous_memory_trace
        assert not any(thread.name == "linescope-ram" for thread in threading.enumerate())
        served.append((path, agent_command))

    monkeypatch.setattr("linescope.ai.server.serve_report", capture)
    demo["main"](ai_agent="codex")

    assert served == [(report, agent_command("codex"))]
    html = report.read_text(encoding="utf-8")
    assert "stale-demo-interface" not in html
    assert 'id="ai-quick"' in html
    assert 'id="ai-goal"' in html
    assert 'id="linescope-ai-context"' in html


def test_script_demo_restores_memory_collection_after_workload_error(monkeypatch, tmp_path):
    """Release time and memory collectors when the script pipeline fails.

    Keep allocation tracing and RAM sampler ownership intact, then allow a
    subsequent session to start after cleanup.

    """
    demo = runpy.run_path(str(REPO_ROOT / "examples/script_example.py"))
    sessions = []
    previous_trace = sys.gettrace()
    previous_memory_trace = tracemalloc.is_tracing()
    monkeypatch.chdir(tmp_path)

    def collect(**options) -> Session:
        """Retain the example's real memory collector in a controlled session.

        Parameters
        ----------
        **options : Any
            Profiling options supplied by the script example.

        Returns
        -------
        [Session]
            Owned session with deterministic tracing and no display.

        """
        assert options["memory"] is True
        options.update(backend="trace", display="none", notebooks=False)
        session = Session(**options)
        sessions.append(session)
        return session

    def fail_readings(_source: str):
        """Fail after the profiled pipeline has generated its sensor records.

        Parameters
        ----------
        _source : str
            Generated CSV retained until error cleanup finishes.

        """
        raise RuntimeError("Script workload failed")

    demo["main"].__globals__["profile"] = collect
    demo["main"].__globals__["load_readings"] = fail_readings
    with pytest.raises(RuntimeError, match="Script workload failed"):
        demo["main"]()
    assert sessions[0].state is SessionState.STOPPED
    assert sys.gettrace() is previous_trace
    assert tracemalloc.is_tracing() is previous_memory_trace
    assert not any(thread.name == "linescope-ram" for thread in threading.enumerate())
    assert not (tmp_path / "linescope.html").exists()
    with Session(backend="trace", memory=True, display="none", notebooks=False, spark=False):
        pass


@pytest.fixture
def package_demo(monkeypatch):
    """Provide the package example and a controlled profiling factory.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    monkeypatch.syspath_prepend(str(REPO_ROOT / "examples"))
    demo = runpy.run_path(str(REPO_ROOT / "examples/package_example.py"))
    sessions = []

    def collect(**options):
        """Provide the controlled behavior used by this test.

        Create a controlled session while checking forwarded profiling options.

        """
        assert "backend" not in options
        assert options["memory"] is True
        options.update(backend="trace", memory=False)
        session = Session(**options)
        sessions.append(session)
        return session

    demo["main"].__globals__["profile"] = collect
    return demo, sessions


def test_package_demo_captures_cross_module_sources_and_links(package_demo, monkeypatch, tmp_path):
    """Verify package demo captures cross module sources and links.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    demo, sessions = package_demo
    previous_trace = sys.gettrace()
    monkeypatch.chdir(tmp_path)
    demo["main"]()

    session = sessions[0]
    assert session.state is SessionState.STOPPED
    assert sys.gettrace() is previous_trace
    result = session.result
    paths = {
        Path(unit.path).relative_to(REPO_ROOT / "examples").as_posix()
        for unit in result.sources.values()
    }
    assert {
        "package_example.py",
        "sample_package/__main__.py",
        "sample_package/helpers.py",
    } <= paths
    assert "script_example.py" not in paths
    helper = next(unit for unit in result.sources.values() if unit.path.endswith("/helpers.py"))
    assert helper.source == (REPO_ROOT / "examples/sample_package/helpers.py").read_text(
        encoding="utf-8"
    )
    _, symbol_refs = build_navigation(result.sources)
    references = [ref for values in symbol_refs.values() for ref in values]
    assert {
        ref.name for ref in references if ref.target and ref.target.source_id == helper.id
    } >= {
        "prepare",
        "calculate",
    }
    assert any(
        line.location.source_id == helper.id and line.hits for line in result.root_run.lines
    )
    html = (tmp_path / "package.html").read_text(encoding="utf-8")
    assert "helpers.py" in html
    assert "__main__.py" in html
    assert "</html>" in html


def test_package_demo_restores_collection_after_workload_error(
    package_demo, monkeypatch, tmp_path
):
    """Verify package demo restores collection after workload error.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    demo, sessions = package_demo
    previous_trace = sys.gettrace()
    monkeypatch.chdir(tmp_path)

    def fail_workload(*, size):
        """Raise a workload error after the package example starts collection.

        Run the relevant example with controlled integrations and inspect report
        contents, configuration, or resource cleanup.

        """
        assert size > 0
        raise RuntimeError("Package workload failed")

    demo["main"].__globals__["run_package"] = fail_workload
    with pytest.raises(RuntimeError, match="Package workload failed"):
        demo["main"]()
    assert sessions[0].state is SessionState.STOPPED
    assert sys.gettrace() is previous_trace
    assert not (tmp_path / "package.html").exists()
    with Session(backend="trace", display="none", notebooks=False, spark=False):
        pass


@pytest.mark.parametrize("name", ["notebook_example", "spark_example"])
def test_notebook_demos_use_default_trace_backend_and_memory(name):
    """Use the default Trace backend and enable memory in every notebook.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    notebook = json.loads(
        (REPO_ROOT / "examples/notebooks" / f"{name}.ipynb").read_text(encoding="utf-8")
    )
    requests = []
    for cell in notebook["cells"]:
        if cell["cell_type"] != "code":
            continue
        code = "".join(cell["source"])
        if code.startswith("%%profile"):
            options = code.splitlines()[0].split()
            assert "--backend" not in options
            assert "--memory" in options
            assert "--inline" not in options
            requests.append(code)
            continue
        if code.startswith("%"):
            continue
        for node in ast.walk(ast.parse(code)):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id == "profile")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "start")
            ):
                keywords = {item.arg: ast.literal_eval(item.value) for item in node.keywords}
                assert "backend" not in keywords
                assert keywords["memory"] is True
                assert "inline" not in keywords
                requests.append(node)
    assert requests


@pytest.mark.parametrize("exit_code", [0, 2])
def test_spark_demo_output_filters_only_boilerplate_on_success(exit_code: int):
    """Keep demo results and diagnostics on their original streams.

    Simulate JVM startup and Windows cleanup output without launching Spark.
    A failing demo must return its exit status and show every diagnostic.

    Parameters
    ----------
    exit_code : int
        Status returned by the simulated demo.

    """
    results = "Rows: 30000; report: spark.html\n"
    cleanup = "SUCCESS: The process with PID 123 (child process of PID 42) has been terminated.\n"
    startup = (
        "WARNING: Using incubator modules: jdk.incubator.vector\n"
        "26/11/04 19:38:48 WARN Shell: Did not find winutils.exe: "
        "HADOOP_HOME and hadoop.home.dir are unset. -see Spark docs\n"
    )
    exited_gateway = 'ERROR: The process "123" not found.\n'
    diagnostics = "26/11/04 19:38:49 WARN TaskSetManager: Lost task\nERROR: Spark error details\n"
    stderr = startup + diagnostics + exited_gateway
    child_code = (
        f"import sys; sys.stdout.write({(results + cleanup)!r}); "
        f"sys.stderr.write({stderr!r}); sys.exit({exit_code})"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "examples/_spark_demo_output.py"),
            "-c",
            child_code,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == exit_code
    assert result.stdout == (results + cleanup if exit_code else results)
    assert result.stderr == (stderr if exit_code else diagnostics)


@pytest.mark.parametrize("worker_python", [None, "configured-python"])
def test_spark_demo_configures_workers_before_startup(monkeypatch, mocker, worker_python):
    """Verify spark demo configures workers before startup.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    monkeypatch.setattr(os, "environ", os.environ.copy())
    if worker_python is None:
        monkeypatch.delenv("PYSPARK_PYTHON", raising=False)
    else:
        monkeypatch.setenv("PYSPARK_PYTHON", worker_python)

    builder = mocker.Mock()
    builder.master.return_value = builder
    builder.appName.return_value = builder
    builder.config.return_value = builder

    def fail_startup():
        """Reject Spark startup after checking configured worker limits.

        Run the relevant example with controlled integrations and inspect report
        contents, configuration, or resource cleanup.

        """
        assert os.environ["PYSPARK_PYTHON"] == (worker_python or sys.executable)
        raise RuntimeError("Spark startup unavailable")

    builder.getOrCreate.side_effect = fail_startup
    sql = ModuleType("pyspark.sql")
    sql.SparkSession = SimpleNamespace(builder=builder)
    sql.functions = ModuleType("pyspark.sql.functions")
    monkeypatch.setitem(sys.modules, "pyspark", ModuleType("pyspark"))
    monkeypatch.setitem(sys.modules, "pyspark.sql", sql)
    demo = runpy.run_path(str(REPO_ROOT / "examples/spark_example.py"))
    # This check owns worker selection; Java setup is covered independently.
    demo["main"].__globals__["prepare_java"] = lambda: None

    with pytest.raises(RuntimeError, match="Spark startup unavailable"):
        demo["main"]()
    builder.config.assert_any_call("spark.ui.showConsoleProgress", "false")
    builder.getOrCreate.assert_called_once_with()


def test_spark_notebook_uses_the_script_workload_and_cleanup():
    """Verify spark notebook uses the script workload and cleanup.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    script = ast.parse((REPO_ROOT / "examples/spark_example.py").read_text(encoding="utf-8"))
    imports = [node for node in script.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    main = next(
        node for node in script.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    helpers = [
        node for node in script.body if isinstance(node, ast.FunctionDef) and node.name != "main"
    ]
    workload = main.body[1:] if ast.get_docstring(main) is not None else main.body
    notebook = json.loads(
        (REPO_ROOT / "examples/notebooks/spark_example.ipynb").read_text(encoding="utf-8")
    )
    code = "\n\n".join(
        "".join(cell["source"])
        for cell in notebook["cells"]
        if cell["cell_type"] == "code" and cell["id"] != "spark-report"
    )
    expected = ast.Module(body=[*imports, *helpers, *workload], type_ignores=[])
    assert ast.dump(ast.parse(code)) == ast.dump(expected)


@pytest.fixture
def spark_java_setup(monkeypatch):
    """Load the Spark example Java discovery helper without starting Spark.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    sql = ModuleType("pyspark.sql")
    sql.SparkSession = SimpleNamespace(builder=None)
    sql.functions = ModuleType("pyspark.sql.functions")
    monkeypatch.setitem(sys.modules, "pyspark", ModuleType("pyspark"))
    monkeypatch.setitem(sys.modules, "pyspark.sql", sql)
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    return runpy.run_path(str(REPO_ROOT / "examples/spark_example.py"))["prepare_java"]


def test_spark_java_setup_preserves_java_on_path(spark_java_setup, monkeypatch):
    """Verify spark java setup preserves java on path.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/java")
    spark_java_setup()
    assert "JAVA_HOME" not in os.environ


def test_spark_java_setup_preserves_explicit_java_home(spark_java_setup, monkeypatch, tmp_path):
    """Verify spark java setup preserves explicit java home.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    executable = tmp_path / "bin" / ("java.exe" if sys.platform == "win32" else "java")
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setenv("JAVA_HOME", str(tmp_path))
    spark_java_setup()
    assert os.environ["JAVA_HOME"] == str(tmp_path)


def test_spark_java_setup_rejects_invalid_explicit_home(spark_java_setup, monkeypatch, tmp_path):
    """Verify spark java setup rejects invalid explicit home.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    monkeypatch.setenv("JAVA_HOME", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/java")
    with pytest.raises(SystemExit, match=r"JAVA_HOME points to .* is missing"):
        spark_java_setup()
    assert os.environ["JAVA_HOME"] == str(tmp_path)


@pytest.mark.parametrize("saved_hive", ["user", "machine", None])
def test_spark_java_setup_reads_saved_windows_environment(
    spark_java_setup, monkeypatch, tmp_path, saved_hive
):
    """Verify spark java setup reads saved windows environment.

    Run the relevant example with controlled integrations and inspect report
    contents, configuration, or resource cleanup.

    """
    executable = tmp_path / "bin/java.exe"
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setattr(sys, "platform", "win32")
    registry = ModuleType("winreg")
    registry.HKEY_CURRENT_USER = "user"
    registry.HKEY_LOCAL_MACHINE = "machine"

    class Key:
        """Emulate a Windows registry key for Java discovery tests.

        Attributes
        ----------
        hive : str
            Simulated Windows registry hive used to select a saved Java path.

        """

        def __init__(self, hive):
            """Initialize the controlled test state and recorded observations.

            Retain only the state needed to observe arguments, results, and
            cleanup in the surrounding test.

            """
            self.hive = hive

        def __enter__(self):
            """Return the simulated resource when entering its context.

            Keep the same object available to calls inside the managed block.

            """
            return self

        def __exit__(self, *_args):
            """Leave the simulated resource context without suppressing errors.

            Return a false value so the surrounding test still observes any
            original exception.

            """
            return False

    def read_value(key, name):
        """Return a configured saved Java path from the simulated registry key.

        Run the relevant example with controlled integrations and inspect report
        contents, configuration, or resource cleanup.

        """
        assert name == "JAVA_HOME"
        if key.hive == saved_hive:
            return str(tmp_path), 1
        raise FileNotFoundError("JAVA_HOME")

    registry.OpenKey = lambda hive, _path: Key(hive)
    registry.QueryValueEx = read_value
    monkeypatch.setitem(sys.modules, "winreg", registry)
    if saved_hive is None:
        with pytest.raises(SystemExit, match="Local Spark requires Java"):
            spark_java_setup()
        assert "JAVA_HOME" not in os.environ
    else:
        spark_java_setup()
        assert os.environ["JAVA_HOME"] == str(tmp_path)
