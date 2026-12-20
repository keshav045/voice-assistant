"""Opt-in Python runner for trusted local use."""

from agent.production import production

import ast
import os
import subprocess
import sys
from typing import Any, Dict


def run_python_code(code: str) -> Dict[str, Any]:
    """Execute a Python snippet on the host when the operator enables it.
    
    Args:
        code: Python source code string to execute.
        
    Returns:
        Dict with success status, stdout output, and spoken summary.
    """
    if production() or os.environ.get("ENABLE_HOST_PYTHON", "").strip().lower() not in {"1", "true", "yes"}:
        return {"success": False, "error": "Host Python execution is disabled.",
                "spoken": "Python execution is disabled. I can help write or explain the code."}

    clean_code = code.strip()
    if not clean_code:
        return {"success": False, "output": "No code provided.", "spoken": "No code was provided to run."}

    # AST validation: inspect imported modules and dangerous builtins
    try:
        tree = ast.parse(clean_code)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in getattr(node, "names", [])]
                module_name = getattr(node, "module", "") or ""
                all_mods = names + ([module_name] if module_name else [])
                for m in all_mods:
                    if any(blocked in m for blocked in ["os", "subprocess", "sys", "shutil", "socket", "importlib", "urllib", "requests"]):
                        return {
                            "success": False,
                            "error": f"Security restriction: module '{m}' is blocked by AST check.",
                            "spoken": f"Security restriction: module '{m}' is blocked.",
                        }
            if isinstance(node, ast.Call):
                # Check for open(), exec(), eval(), __import__()
                if isinstance(node.func, ast.Name) and node.func.id in ["open", "__import__", "exec", "eval"]:
                    return {
                        "success": False,
                        "error": f"Security restriction: '{node.func.id}' is blocked.",
                        "spoken": f"Security restriction: function '{node.func.id}' is blocked.",
                    }
                elif isinstance(node.func, ast.Attribute) and node.func.attr in ["system", "popen", "remove", "unlink", "rmdir"]:
                    return {
                        "success": False,
                        "error": f"Security restriction: '{node.func.attr}' is blocked.",
                        "spoken": f"Security restriction: '{node.func.attr}' is blocked.",
                    }
    except SyntaxError as syn_err:
        return {
            "success": False,
            "error": f"SyntaxError: {syn_err}",
            "spoken": f"Syntax error in code: {syn_err}",
        }

    # Only pass the host settings needed to start Python. The subprocess retains OS permissions.
    child_env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "TEMP", "TMP") if name in os.environ}
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", clean_code],
            env=child_env,
            capture_output=True,
            text=True,
            timeout=2.5,
        )
        if proc.returncode != 0:
            err_line = (proc.stderr or "").strip().splitlines()[-1] if (proc.stderr or "").strip() else "Non-zero exit code"
            return {
                "success": False,
                "code": clean_code,
                "error": err_line,
                "spoken": f"Code execution returned an error: {err_line}",
            }
        
        output = (proc.stdout or "").strip()
        if not output:
            output = "Code executed successfully with no stdout output."
        spoken_out = output[:200] + ("..." if len(output) > 200 else "")
        return {
            "success": True,
            "code": clean_code,
            "output": output,
            "spoken": f"The code executed successfully. Output: {spoken_out}",
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "code": clean_code,
            "error": "Execution timed out after 2.5 seconds.",
            "spoken": "Code execution timed out.",
        }
    except Exception as e:
        return {
            "success": False,
            "code": clean_code,
            "error": str(e),
            "spoken": f"Execution failed: {e}",
        }
