"""
AI Test Case Generation — generation job (pure logic).

Writes a low-level test design for each selected high-level test case. The model
works as an agent on the release's code: for every case it looks up the
functions, limits, callers and ports it needs with the same read-only tools as
AI Chat and Target Tests (Logic_AI_Tools), then writes the steps. It used to be
given the files that shared most words with the test case, and a generated file
that repeats every name won that count.

Qt-free; the job manager runs `run_generation_job` as the `generate_tests` job.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from Application_Logic import Logic_AI_Context as ctx
from Application_Logic import Logic_AI_Providers as providers

# After this many cases in a row fail, the rest would too (server down, quota used).
_GIVE_UP_AFTER = 2

AGENT_RULES = """- Before writing, look up what this test case needs: the functions under test and their conditions, the variables and values that decide the branches, who calls the functions and how often, and the port.
- Use names, values and limits exactly as the code has them. Never invent a function, variable, signal or number.
- When the code doesn't have something the test case asks for, write "Not found in the source: …" at that step.
- Reply with the finished test design only: no account of your search, and no text before or after it."""

_VERBS = {
    "find_symbols": "looking for", "get_function": "reading", "find_references": "uses of",
    "get_call_graph": "call graph of", "get_ports": "ports", "search_code": "searching",
    "read_file": "reading", "list_files": "listing files", "get_mind_map": "reading the mind map",
    "get_requirements": "reading the requirements", "get_diff": "reading the diff",
}


@dataclass
class CodeAgent:
    """What lets the model read the code: its tools, what runs them, the mind map
    and the context window it all has to fit."""
    tools: list = field(default_factory=list)
    executor: Optional[object] = None
    mind_map: str = ""
    window: Optional[int] = None
    options: Dict = field(default_factory=dict)


def describe_call(name: str, args: dict) -> str:
    args = args if isinstance(args, dict) else {}      # a model can send anything
    value = args.get("names") or next(
        (args[k] for k in ("query", "name", "path", "filter", "pattern", "file_path")
         if args.get(k)), "")
    if isinstance(value, (list, tuple)):
        value = ", ".join(map(str, value))
    return f"{_VERBS.get(name, name)} {str(value)[:80]}".strip()


def _count(n: float) -> str:
    return str(int(n)) if n < 1000 else f"{n / 1000:.1f}k"


def usage_text(usage: Dict) -> str:
    """'1.2 credits · 2.1k new + 21.7k cached in · 448 out'."""
    cached = usage.get("cached_tokens", 0)
    fresh = max(0, usage.get("input_tokens", 0) - cached)
    parts = [f"{usage['credits']:.2f} credits"] if usage.get("credits") else []
    parts.append(f"{_count(fresh)} new + {_count(cached)} cached in" if cached
                 else f"{_count(fresh)} in")
    parts.append(f"{_count(usage.get('output_tokens', 0))} out")
    return " · ".join(parts)


def _system_prompt(rules: str, prompt: str, agent: CodeAgent) -> str:
    from Application_Logic import Logic_AI_Tools as ai_tools
    parts = [ctx.build_system_prompt(rules, prompt)]
    if agent.tools:
        parts.append("# LOOKING UP THE CODE\n" + AGENT_RULES + "\n"
                     + ai_tools.lookup_rules({t.name for t in agent.tools}))
    if agent.mind_map:
        parts.append("# CODE MIND MAP\n" + agent.mind_map)
    return "\n\n".join(parts)


def _in_use_name(model_name: str) -> str:
    """Where designs go when <Model>_LowLevel.md can't be written."""
    return f"{model_name} new"


def _earlier_designs(output_dir: str, model_name: str,
                     all_cases: List[Dict]) -> Tuple[Dict[str, str], List[str]]:
    """The designs of earlier runs, the newest file last so that it wins."""
    names = [n for n in (model_name, _in_use_name(model_name))
             if os.path.isfile(ctx.lowlevel_path(output_dir, n))]
    names.sort(key=lambda n: os.path.getmtime(ctx.lowlevel_path(output_dir, n)))
    designs: Dict[str, str] = {}
    unmatched: List[str] = []
    for n in names:
        found, other = ctx.read_lowlevel_output(output_dir, n, all_cases)
        designs.update(found)
        unmatched += [b for b in other if b not in unmatched]
    return designs, unmatched


_save_lock = threading.Lock()


def _save(output_dir: str, model_name: str, file_name: str, hlt_title: str, all_cases: List[Dict],
          designs: Dict[str, str]) -> str:
    """Write this run's designs into the file with what is in it now: another run,
    such as the overnight queue's, may have added its own since."""
    with _save_lock:
        others, unmatched = _earlier_designs(output_dir, model_name, all_cases)
        return ctx.write_lowlevel_output(output_dir, file_name, hlt_title, all_cases,
                                         {**others, **designs}, unmatched)


def run_generation_job(provider_id, model, rules, prompt, output_dir, model_name, hlt_title,
                       test_cases: List[Dict], agent: Optional[CodeAgent] = None,
                       all_cases: Optional[List[Dict]] = None,
                       progress_cb: Callable[..., None] = lambda msg, percent=None: None,
                       case_done_cb: Callable[[str, str], None] = lambda tc_id, text: None,
                       usage_cb: Callable[[Dict], None] = lambda usage: None,
                       case_over_cb: Callable[[], None] = lambda: None,
                       stop_check: Callable[[], bool] = lambda: False) -> Dict:
    """Generate the low-level design of each case in ``test_cases`` and write
    <Model>_LowLevel.md. Run me on a worker thread.

    The file is written after every case, so what is finished survives a failure
    or a stop. ``all_cases`` (the whole design file, in order) lets designs
    generated earlier for the other cases stay in it.

    Returns {output_path, cases, failed: [{id, title, error}], stopped, usage}.
    Raises when nothing could be generated.
    """
    agent = agent or CodeAgent()
    all_cases = all_cases or test_cases
    if agent.tools:
        progress_cb(f"The AI reads the code with {len(agent.tools)} tools"
                    + (" and the mind map." if agent.mind_map
                       else ". There is no mind map for this model; building one helps it."))
    else:
        progress_cb("No source or Code Map in this release: the tests are written from the "
                    "test cases alone.")
    system = _system_prompt(rules, prompt, agent)
    designs: Dict[str, str] = {}             # this run's
    _designs, unmatched = _earlier_designs(output_dir, model_name, all_cases)
    if unmatched:
        progress_cb(f"{len(unmatched)} earlier design(s) match no test case of this file any "
                    "more; they stay at the end of the output file.")
    total: Dict[str, float] = {}
    done, failed = 0, []
    in_a_row = 0
    stopped = unsaved = False
    path = None
    first_error: Optional[Exception] = None

    for i, tc in enumerate(test_cases, 1):
        head = f"[{i}/{len(test_cases)}]"
        if stop_check():
            stopped = True
            break
        progress_cb(f"{head} {tc['title']}", (i - 1) / len(test_cases) * 100)
        spent: Dict[str, float] = {}
        lookups = [0]

        def on_usage(u, _spent=spent):
            usage_cb(u)
            for k, v in u.items():
                _spent[k] = _spent.get(k, 0) + v
                total[k] = total.get(k, 0) + v

        def on_call(name, args, _head=head, _n=lookups):
            _n[0] += 1
            progress_cb(f"{_head}   {describe_call(name, args)}")

        try:
            text = providers.generate_with_tools(
                provider_id, model, ctx.build_case_message(tc["raw"]), agent.tools,
                tool_executor=(agent.executor.execute if agent.executor
                               else (lambda n, a: "(no tools)")),
                system_prompt=system, options=agent.options, stop_check=stop_check,
                on_tool_call=on_call, on_usage=on_usage, context_window=agent.window,
                on_context_freed=getattr(agent.executor, "forget", None))
            text = ctx.clean_generated(text)
            if not text:
                raise providers.AIGenerationError("The model returned no test design.")
        except providers.AIStopped:
            stopped = True
            break
        except Exception as e:  # noqa: BLE001 — one case must not lose the others
            first_error = first_error or e
            failed.append({"id": tc["id"], "title": tc["title"], "error": str(e)})
            progress_cb(f"{head} ✗ {tc['title']}: {e}")
            in_a_row += 1
            if isinstance(e, providers.AIAuthError) or in_a_row >= _GIVE_UP_AFTER:
                rest = len(test_cases) - i
                if rest:
                    progress_cb(f"Stopped here: {rest} more case(s) would fail the same way.")
                break
            continue
        finally:
            # The next case is a new conversation: it hasn't seen these results.
            if hasattr(agent.executor, "forget"):
                agent.executor.forget()
            case_over_cb()
        in_a_row = 0
        done += 1
        designs[tc["id"]] = text
        try:
            path = _save(output_dir, model_name, model_name, hlt_title, all_cases, designs)
            unsaved = False
        except OSError as e:                 # e.g. open in Word on Windows
            unsaved = True
            progress_cb(f"{head} Couldn't save yet, trying again after the next one: {e}")
        case_done_cb(tc["id"], text)
        progress_cb(f"{head} ✓ {tc['title']} — {lookups[0]} lookups · {usage_text(spent)}",
                    i / len(test_cases) * 100)

    if unsaved:
        try:
            path = _save(output_dir, model_name, model_name, hlt_title, all_cases, designs)
        except OSError:
            path = _save(output_dir, model_name, _in_use_name(model_name), hlt_title, all_cases,
                         designs)
            progress_cb(f"The output file is in use, so this was saved as {path}")
    if not done and first_error is not None and not (stopped or stop_check()):
        if total:
            progress_cb(f"Used {usage_text(total)}")
        raise first_error
    return {"output_path": path, "cases": done, "failed": failed, "stopped": stopped,
            "usage": total}
