# Optional command runner: uv tool install rust-just
# Run `just sync` to install everything; other recipes sync without pruning.
set windows-shell := ["powershell.exe", "-NoLogo", "-Command"]

default:
    @just --list

# Install every extra and dependency group from the lockfile.
sync:
    uv sync --locked --all-extras --all-groups

build:
    uv build

test *args:
    uv run pytest {{args}}

lint:
    uv run ruff check .
    uv run ruff format --check .
    uv run ty check

# Run every pre-commit hook against all tracked files.
pre-commit:
    uv run pre-commit run --all-files

format:
    uv run ruff check --fix .
    uv run ruff format .

tox *args:
    uv run tox {{args}}

docs dev_addr="127.0.0.1:8001":
    uv run python -m mkdocs serve --dev-addr {{dev_addr}}

docs-build:
    uv run python -m mkdocs build --strict

spark-test:
    uv run tox -e spark

# Execute all example notebooks with nbmake; requires Java on PATH.
notebook-test:
    uv run tox -e notebooks

alias demo := demo-script

# Run the script example; pass --ai-agent codex to open the live viewer.
demo-script *args:
    uv run python examples/script_example.py {{args}}

# Use the checkout's kernel and keep executed notebooks in reports/.
_demo-notebook name report extra_args *viewer_args:
    uv run --group demo --extra notebook {{extra_args}} python -m ipykernel install --sys-prefix --name python3
    uv run --group demo --extra notebook {{extra_args}} python {{ if name == "spark_example" { "examples/_spark_demo_output.py " } else { "" } }}-m nbconvert --to notebook --execute --ExecutePreprocessor.timeout=600 --output-dir reports --output {{name}} examples/notebooks/{{name}}.ipynb
    uv run --group demo --extra notebook {{extra_args}} python -m nbformat.sign reports/{{name}}.ipynb
    uv run --group demo --extra notebook {{extra_args}} {{ if viewer_args == "" { "python -m jupyterlab --ServerApp.root_dir=. reports/" + name + ".ipynb" } else { "linescope --serve examples/notebooks/" + report + " " + viewer_args } }}

# Execute the notebook example and open JupyterLab or the live report viewer.
demo-notebook *viewer_args: (_demo-notebook "notebook_example" "notebook.html" "" viewer_args)

# Execute the NVIDIA CUDA notebook and open JupyterLab or the live report viewer.
demo-gpu *viewer_args: (_demo-notebook "gpu_example" "gpu.html" "--group gpu --extra scalene" viewer_args)

# Execute the Spark notebook and open JupyterLab or the live report viewer.
demo-spark-notebook *viewer_args: (_demo-notebook "spark_example" "spark.html" "--group spark" viewer_args)

open_spark_report := '''python -c "from pathlib import Path; import webbrowser; webbrowser.open(Path('spark.html').resolve().as_uri())"'''

# Run the local Spark example; pass --ai-agent codex to open the live viewer.
demo-spark *viewer_args:
    @uv run --group spark python examples/_spark_demo_output.py examples/spark_example.py
    @uv run {{ if viewer_args == "" { open_spark_report } else { "linescope --serve spark.html " + viewer_args } }}
