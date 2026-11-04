"""LineScope.

Author: Mavs
Description: Filter routine startup and shutdown output in local Spark demos.

"""

import re
import subprocess
import sys

_SPARK_BOILERPLATE = re.compile(
    r"WARNING: Using incubator modules: jdk\.incubator\.vector"
    r"|Using Spark's default log4j profile: org/apache/spark/log4j2-defaults\.properties"
    r'|Setting default log level to "WARN"\.'
    r"|To adjust logging level use sc\.setLogLevel\(newLevel\)\. "
    r"For SparkR, use setLogLevel\(newLevel\)\."
    r"|\d{2}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} WARN (?:"
    r"Shell: Did not find winutils\.exe: .*HADOOP_HOME and hadoop\.home\.dir are unset\..*"
    r"|NativeCodeLoader: Unable to load native-hadoop library for your platform"
    r"\.\.\. using builtin-java classes where applicable)"
    r"|SUCCESS: The process with PID \d+(?: \(child process of PID \d+\))? has been terminated\."
    # In a notebook, the gateway can exit before PySpark's taskkill runs.
    r'|ERROR: The process "\d+" not found\.'
)


def _without_boilerplate(output: str) -> str:
    """Remove recognized local Spark messages from a successful demo stream.

    Parameters
    ----------
    output : str
        Captured standard output or standard error from the demo process.

    Returns
    -------
    str
        The original stream with known boilerplate lines removed.

    """
    return "".join(
        line
        for line in output.splitlines(keepends=True)
        if not _SPARK_BOILERPLATE.fullmatch(line.rstrip("\r\n"))
    )


def main(args: list[str]) -> int:
    """Run a demo and forward its output with the original exit status.

    Capture the streams in the parent so it also sees messages from Java
    and from PySpark's Windows gateway cleanup at interpreter exit.
    Forward complete diagnostics when the demo fails.

    Parameters
    ----------
    args : list[str]
        Python script or module invocation to run in the demo environment.

    Returns
    -------
    int
        Exit status of the demo process.

    """
    result = subprocess.run(
        [sys.executable, *args],
        check=False,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if result.returncode == 0:
        sys.stdout.write(_without_boilerplate(result.stdout))
        sys.stderr.write(_without_boilerplate(result.stderr))
    else:
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
