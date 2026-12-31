import logging
from rich.console import Console
from rich.markdown import Markdown
from rich.rule import Rule

from holmes.config import Config
from holmes.core.tool_calling_llm import LLMResult
from holmes.core.tools import Toolset, print_data_source_note
from holmes.plugins.destinations import DestinationType
from holmes.plugins.interfaces import Issue
from holmes.utils.colors import AI_COLOR


def handle_result(
    result: LLMResult,
    console: Console,
    destination: DestinationType,
    config: Config,
    issue: Issue,
    show_tool_output: bool,
    add_separator: bool,
    log_costs: bool = False,
    toolsets: list[Toolset] | None = None,
):
    if destination == DestinationType.CLI:
        if show_tool_output and result.tool_calls:
            for tool_call in result.tool_calls:
                console.print("[bold magenta]Used Tool:[/bold magenta]", end="")
                # we need to print this separately with markup=False because it contains arbitrary text and we don't want console.print to interpret it
                console.print(
                    f"{tool_call.description}. Output=\n{tool_call.result}",
                    markup=False,
                )

        console.print(f"[bold {AI_COLOR}]AI:[/bold {AI_COLOR}]", end=" ")
        console.print(Markdown(result.result))  # type: ignore

        if toolsets:
            print_data_source_note(toolsets, console)

        if log_costs and result.total_cost > 0:
            console.print(
                f"\n[bold yellow]💰 Total Cost:[/bold yellow] ${result.total_cost:.6f}"
            )
            console.print(
                f"[dim]Tokens: {result.prompt_tokens:,} prompt + {result.completion_tokens:,} completion = {result.total_tokens:,} total[/dim]"
            )

        if add_separator:
            console.print(Rule())

    elif destination == DestinationType.SLACK:
        slack = config.create_slack_destination()
        slack.send_issue(issue, result)

    elif destination == DestinationType.WEBHOOK:
        webhook = config.create_webhook_destination()
        try:
            webhook.send_issue(issue, result)
        except Exception as exc:
            logging.error("Failed to send issue to Webhook: %s", exc)
