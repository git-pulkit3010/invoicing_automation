"""How the prompt reaches the agent program: once, and intact on every OS."""
from invoice_check.agent import DEFAULT_AGENT_CMD, prompt_channel, split_command

PROMPT = 'line one\nwith "quotes" & a pipe |\nline three'


def argv_for(template):
    return [a.replace("{prompt}", PROMPT).replace("{work}", "W") for a in template]


def test_default_command_gets_the_prompt_as_an_argument_only():
    t = split_command(DEFAULT_AGENT_CMD)
    argv, stdin = prompt_channel(t, argv_for(t), PROMPT, shell=False)
    assert argv[-1] == PROMPT and stdin == ""


def test_through_cmd_exe_the_prompt_goes_on_stdin_and_not_on_the_command_line():
    t = split_command(DEFAULT_AGENT_CMD)
    argv, stdin = prompt_channel(t, argv_for(t), PROMPT, shell=True)
    assert stdin == PROMPT
    assert all("line one" not in a for a in argv) and argv[-1] != "--"
    assert argv[:2] == ["claude", "-p"]


def test_a_command_without_a_prompt_placeholder_reads_stdin():
    t = ["my-agent", "--json"]
    assert prompt_channel(t, list(t), PROMPT, shell=False) == (t, PROMPT)
