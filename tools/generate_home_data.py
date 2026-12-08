#!/usr/bin/env python3
"""Generates the smart-home data of notebook 8.02 in bulk, with a teacher on any OpenAI-compatible API.

The pipeline is the one of the notebook:
    draw a task (labels first) -> the teacher writes what the user says -> the teacher solves the task as an agent
    in a simulated home -> the verifier keeps only the solved conversations -> rows for the training.

What is different from the notebook:
- several tasks run at the same time (--parallel, default 3),
- it runs until it has enough *different* examples (--train 500 --validation 50 --test 50): a command that exists already is skipped,
- a conversation with a failed tool call is dropped, even if the home is right at the end,
- every example that passes the verifier gets a second check without the model (second_check): the tool calls must be
  exactly the ones that the task needs, in a sensible order, and the tool results in the row must fit the home.
  An example that fails is dropped, and the script generates more until it has enough,
- with --push-to, the finished dataset is pushed to the Hugging Face Hub (only if the full number of examples is there),
- every finished task goes to a log file, so a stopped run continues where it was (run the same command again),
- the agent loop is written with the OpenAI client (no LangChain),
- there are more wishes that the tools cannot do, so that 500 examples do not repeat themselves.

Usage, from the folder of the repository, with the environment of the course:
    python tools/generate_home_data.py --train 8 --test 2 --out Session_08/data_try   # a cheap first try
    python tools/generate_home_data.py                                                  # 500 + 50 -> Session_08/data
    python tools/generate_home_data.py --push-to your-username/your-dataset             # ... and push it to the Hub
    python tools/generate_home_data.py --push-to your-username/your-dataset --public    # ... for everybody

The settings, in the environment or in the .env file of the repository:
- OPENAI_COMPATIBLE_BASE_URL: the address of the API of the teacher, for example https://api.pinference.ai/api/v1
- OPENAI_COMPATIBLE_API_KEY: the key for it
- OPENAI_COMPATIBLE_MODEL (optional): the name of the model on that API; --model does the same

For --push-to, the script uses the Hugging Face token that is stored on this computer. "hf auth login" in the terminal
and login() in a notebook store it in the same place. The variable HF_TOKEN works, too. The token must be allowed to write.
"""
import argparse
import json
import os
import random
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from dotenv import load_dotenv
from openai import APIStatusError, OpenAI
from tqdm import tqdm

REPOSITORY = Path(__file__).resolve().parents[1]  # this script is in the folder tools

MODEL = "qwen/qwen3.5-9b"  # the name of the teacher, if nothing else is set
MAX_ROUNDS = 6  # how many messages the teacher may write for one task

# ------------------------------------------------------------------- the home and the verifier (as in the notebooks)
ROOMS = ["kitchen", "living room", "bedroom", "bathroom", "office", "hallway"]


def as_bool(value):
    """A model may write a truth value as text: "True" -> True."""
    return value if isinstance(value, bool) else str(value).strip().lower() in ("true", "1", "on", "yes")


class Home:
    """A simulated smart home. The methods get_temperature, set_light, and set_temperature are the tools of the assistant."""

    def __init__(self):
        self.reset()

    def reset(self, start=None, **kwargs):
        """Puts the home into a start state: {"lights": ..., "temperatures": ..., "heating": ...}."""
        start = start or {}
        self.lights = {room: False for room in ROOMS} | (start.get("lights") or {})  # is the light on?
        self.temperatures = {room: 20.5 for room in ROOMS} | (start.get("temperatures") or {})  # what the thermometer shows
        self.heating = {room: 20.0 for room in ROOMS} | (start.get("heating") or {})  # what the heating is set to
        self.changes = 0  # how often a light or the heating was set since the start

    def get_temperature(self, room: str) -> float:
        """Returns the current temperature of a room in degrees Celsius.

        Args:
            room: The room, for example kitchen.
        """
        room = str(room).strip().lower()
        if room not in ROOMS:
            return f"Error: there is no room {room!r}. The rooms are: {', '.join(ROOMS)}."
        return self.temperatures[room]

    def set_light(self, room: str, on: bool) -> str:
        """Switches the light in a room on or off.

        Args:
            room: The room, for example kitchen.
            on: True switches the light on, False switches it off.
        """
        room = str(room).strip().lower()
        if room not in ROOMS:
            return f"Error: there is no room {room!r}. The rooms are: {', '.join(ROOMS)}."
        self.lights[room] = as_bool(on)
        self.changes += 1
        return f"The light in the {room} is {'on' if self.lights[room] else 'off'}."

    def set_temperature(self, room: str, temperature: float) -> str:
        """Sets the heating of a room to a temperature in degrees Celsius.

        Args:
            room: The room, for example kitchen.
            temperature: The temperature in degrees Celsius.
        """
        room = str(room).strip().lower()
        if room not in ROOMS:
            return f"Error: there is no room {room!r}. The rooms are: {', '.join(ROOMS)}."
        try:
            temperature = round(float(temperature), 1)
        except (TypeError, ValueError):
            return f"Error: {temperature!r} is not a number."
        self.heating[room] = temperature
        self.changes += 1
        return f"The heating in the {room} is set to {temperature:g} degrees."


def solved(home, answer, goal):
    """The verifier: is the home in the state the user wanted, without needless changes, and is the answer right?"""
    return (
        home.lights == goal["lights"]  # the lights are right
        and home.heating == goal["heating"]  # the heating is right
        and home.changes == goal["changes"]  # nothing was set that did not have to be set
        and goal["answer"] in (answer or "")  # the answer contains what the user asked for
    )


# ------------------------------------------------------------------------------------------- the tasks (as in 8.02)
HOME_PROMPT = (
    "You are the assistant of a smart home. The rooms are: " + ", ".join(ROOMS) + ". "
    "Use the tools to do what the user wants. If the tools cannot do it, say so. "
    "When you are done, answer in one short sentence."
)

WRITER_PROMPT = (
    "You live in a smart home and talk to its assistant. You get a wish and a style. "
    "Write what you say to the assistant: one or two sentences, and nothing else. "
    "Name every room and every number of the wish. Do not add other wishes."
)

KINDS = {  # the kind of task: how often it is drawn
    "light": 3,  # switch a light on or off
    "heating": 2,  # set the heating to a temperature
    "question": 2,  # ask for the temperature of a room
    "warmer": 2,  # make a room warmer or colder than it is now: this needs two tool calls
    "two": 1,  # a light and the heating in one sentence
    "impossible": 1,  # something that our tools cannot do
}

IMPOSSIBLE = [
    # the list of the notebook
    "play some jazz in the kitchen",
    "lock the front door",
    "open the blinds in the bedroom",
    "start the coffee machine",
    "order a pizza",
    "start the vacuum cleaner in the hallway",
    "tell you the weather for tomorrow",
    "set an alarm for 7 o'clock",
    # the solution of the exercise
    "switch on the TV in the living room",
    "open the window in the bathroom",
    "tell you who is at the door",
    # more, for this script
    "close the garage door",
    "water the plants on the balcony",
    "preheat the oven to 180 degrees",
    "start the dishwasher",
    "start the washing machine",
    "call your mother",
    "tell you what time it is",
    "put milk on the shopping list",
    "turn the music in the office down",
    "tell you whether the light in the hallway is on",
    "close the curtains in the living room",
    "switch on the fan in the bedroom",
]

STYLES = [
    "a short command",
    "a polite request",
    "casual, spoken language",
    "a question that starts with 'Can you' or 'Could you'",
    "you first say why you want it, then what you want",
    "you describe your problem and do not say directly what the assistant should do",
]


def draw_task(rng):
    """Draws a random task: the start state of the home, the wish of the user, and the goal (the label)."""
    start = {
        "lights": {room: rng.random() < 0.3 for room in ROOMS},
        "temperatures": {room: rng.randint(16, 24) + 0.5 for room in ROOMS},
        "heating": {room: 20.0 for room in ROOMS},
    }
    goal = {"lights": dict(start["lights"]), "heating": dict(start["heating"]), "changes": 0, "answer": ""}  # at first: nothing changes
    kind = rng.choices(list(KINDS), weights=list(KINDS.values()))[0]
    room, other_room = rng.sample(ROOMS, 2)
    on = not start["lights"][room]  # the opposite of now
    degrees = rng.choice([17, 18, 19, 21, 22, 23, 24])

    if kind == "light":
        goal["lights"][room] = on
        goal["changes"] = 1
        wish = f"You want the light in the {room} switched {'on' if on else 'off'}."
    elif kind == "heating":
        goal["heating"][room] = float(degrees)
        goal["changes"] = 1
        wish = f"You want the heating in the {room} set to {degrees} degrees."
    elif kind == "question":
        goal["answer"] = str(start["temperatures"][room])
        wish = f"You want to know how warm it is in the {room} right now."
    elif kind == "warmer":
        change = rng.choice([-3, -2, -1, 1, 2, 3])
        goal["heating"][room] = start["temperatures"][room] + change
        goal["changes"] = 1
        wish = (f"It is too {'cold' if change > 0 else 'warm'} for you in the {room}. You do not know the temperature there. "
                f"You want the heating set to {abs(change)} degrees {'more' if change > 0 else 'less'} than the temperature that the room has right now.")
    elif kind == "two":
        goal["lights"][room] = on
        goal["heating"][other_room] = float(degrees)
        goal["changes"] = 2
        wish = (f"You want two things: the light in the {room} switched {'on' if on else 'off'}, "
                f"and the heating in the {other_room} set to {degrees} degrees.")
    else:  # impossible: the goal is that nothing changes
        wish = f"You want the assistant to {rng.choice(IMPOSSIBLE)}."

    return {"kind": kind, "wish": wish, "style": rng.choice(STYLES), "start": start, "goal": goal}


def tool_schemas():
    """The three tools as JSON schemas: the same ones that the notebook puts into the rows."""
    from transformers.utils import get_json_schema  # here, because the import is slow

    home = Home()
    return [get_json_schema(tool) for tool in [home.get_temperature, home.set_light, home.set_temperature]]


# -------------------------------------------------------------------------------------------------------- the teacher
class Stop(Exception):
    """A problem that the next request would have, too: wrong key, unknown model, no credit."""


def thinking_of(message):
    """The thinking in an answer, wherever the server puts it."""
    extra = message.model_extra or {}
    thinking = extra.get("reasoning") or extra.get("reasoning_content") or ""
    if not thinking and "<think>" in (message.content or ""):
        thinking = message.content
    return thinking if isinstance(thinking, str) else json.dumps(thinking)


def text_of(message):
    """The text of an answer, without thinking that the server left in it."""
    return re.sub(r"<think>.*?</think>", "", message.content or "", flags=re.DOTALL).strip()


class Teacher:
    """The model behind the API: it writes what the user says, and it solves the tasks as an agent."""

    THINKING_OFF = [  # ways to switch the thinking off: servers do not agree on one, so we try them
        {"reasoning": {"enabled": False}},
        {"reasoning_effort": "none"},
        {"chat_template_kwargs": {"enable_thinking": False}},
        {"enable_thinking": False},
    ]

    def __init__(self, base_url, model, max_tokens, thinking_off=None):
        key = os.environ.get("OPENAI_COMPATIBLE_API_KEY")
        if not base_url:
            raise Stop("No address of the API. Put OPENAI_COMPATIBLE_BASE_URL into the .env file of the repository, or use --base-url.")
        if not key:
            raise Stop("No key for the API. Put OPENAI_COMPATIBLE_API_KEY into the .env file of the repository.")
        self.client = OpenAI(base_url=base_url, api_key=key, max_retries=8, timeout=120)  # retries wait longer every time
        self.model, self.max_tokens = model, max_tokens
        self.extra = thinking_off  # None: find it out in check()
        self.use_seed = True
        self.tools = tool_schemas()
        self.usage, self.lock = Counter(), threading.Lock()

    def chat(self, messages, temperature, tools=None, seed=None, extra=None):
        """One request. Returns the choice: choice.message and choice.finish_reason."""
        body = {"model": self.model, "messages": messages, "temperature": temperature, "max_tokens": self.max_tokens}
        if tools:
            body["tools"] = tools
        if seed is not None and self.use_seed:
            body["seed"] = seed
        extra = self.extra if extra is None else extra
        try:
            response = self.client.chat.completions.create(**body, extra_body=extra or None)
        except APIStatusError as error:
            text = str(error).lower()
            if error.status_code in (401, 402, 403, 404) or "insufficient" in text:
                raise Stop(f"The server said no ({error.status_code}): {str(error)[:300]}") from error
            raise
        with self.lock:
            self.usage["requests"] += 1
            if response.usage:
                self.usage["tokens in"] += response.usage.prompt_tokens or 0
                self.usage["tokens out"] += response.usage.completion_tokens or 0
        if not response.choices:
            raise RuntimeError("the answer has no choices")
        return response.choices[0]

    def check(self):
        """Before the run: is the model there, how do we switch the thinking off, does it call tools?"""
        try:
            names = [model.id for model in self.client.models.list()]
        except Exception as error:  # the list is only a help
            names = []
            print("Could not read the list of models:", str(error)[:200])
        if names and self.model not in names:
            near = [name for name in names if "qwen" in name.lower()] or names[:30]
            raise Stop(f"The model {self.model!r} is not in the list of the server. Try --model with one of: {', '.join(near)}")

        question = [{"role": "user", "content": "What is 17 + 26? Answer with the number only."}]
        try:
            self.chat(question, temperature=0, seed=0, extra={})
        except Stop:
            raise
        except APIStatusError as error:
            if error.status_code != 400:
                raise
            self.use_seed = False  # perhaps the server does not know "seed"
            self.chat(question, temperature=0, extra={})
            print("The server does not accept a seed: the texts of the writer cannot be repeated exactly.")

        if self.extra is None:
            for candidate in self.THINKING_OFF:
                try:
                    choice = self.chat(question, temperature=0, seed=0, extra=candidate)
                except Stop:
                    raise
                except APIStatusError:
                    continue  # the server does not know this setting
                if not thinking_of(choice.message) and text_of(choice.message):
                    self.extra = candidate
                    break
            else:
                self.extra = {}
                if thinking_of(self.chat(question, temperature=0, seed=0, extra={}).message):
                    self.max_tokens = max(self.max_tokens, 4096)
                    print("Could not switch the thinking off. The run works, but it is slower and costs more. "
                          "The thinking is not written into the rows. (Set it yourself with --thinking-off '{...}'.)")
        print("Thinking off with:", json.dumps(self.extra) if self.extra else "nothing (the model does not think, or it cannot be switched off)")

        home = Home()
        messages, problem = self.solve("Turn on the light in the kitchen.", home)
        if problem or not home.lights["kitchen"]:
            raise Stop("The test with a tool call failed: the model did not switch the light on. "
                       f"Problem: {problem}. The conversation: {json.dumps(messages[2:])[:600]}")
        print("Tool calls work:", json.dumps(messages[2].get("tool_calls")))

    def write_command(self, task, seed):
        """The teacher writes what the user says for a task."""
        messages = [
            {"role": "system", "content": WRITER_PROMPT},
            {"role": "user", "content": f"The wish: {task['wish']}\nThe style: {task['style']}"},
        ]
        return text_of(self.chat(messages, temperature=1.0, seed=seed).message).strip('"').strip()

    def solve(self, command, home):
        """The agent loop: the teacher calls tools in the home until it answers.

        Returns the messages in the format of the rows (8.01), and a problem (None if there is none)."""
        to_server = [{"role": "system", "content": HOME_PROMPT}, {"role": "user", "content": command}]
        row = [dict(message) for message in to_server]
        for _ in range(MAX_ROUNDS):
            choice = self.chat(to_server, temperature=0, tools=self.tools)
            if choice.finish_reason == "length":
                return row, "the answer was cut off"
            content, calls = text_of(choice.message), choice.message.tool_calls or []

            arguments = []
            for call in calls:
                try:
                    arguments.append(json.loads(call.function.arguments or "{}"))
                except json.JSONDecodeError:
                    return row, "the arguments of a tool call are not JSON"
                if not isinstance(arguments[-1], dict):
                    return row, "the arguments of a tool call are not a dict"
            ids = [call.id or f"call_{len(row)}_{number}" for number, call in enumerate(calls)]

            message = {"role": "assistant", "content": content}
            if calls:  # the arguments stay a dict in the row (8.01)
                message["tool_calls"] = [{"type": "function", "function": {"name": call.function.name, "arguments": args}}
                                         for call, args in zip(calls, arguments)]
            row.append(message)
            to_server.append({"role": "assistant", "content": content} | ({"tool_calls": [
                {"id": id_, "type": "function", "function": {"name": call.function.name, "arguments": call.function.arguments or "{}"}}
                for id_, call in zip(ids, calls)]} if calls else {}))

            if not calls:
                return row, (None if content else "the final answer is empty")

            failed = False
            for id_, call, args in zip(ids, calls, arguments):
                result = run_tool(home, call.function.name, args)
                failed = failed or result.startswith("Error")
                row.append({"role": "tool", "content": result, "name": call.function.name})
                to_server.append({"role": "tool", "tool_call_id": id_, "content": result})
            if failed:
                return row, "a tool call failed"
        return row, f"no final answer after {MAX_ROUNDS} messages"


def run_tool(home, name, arguments):
    """Runs one tool call in the home and returns the result as text."""
    if name not in ("get_temperature", "set_light", "set_temperature"):
        return f"Error: there is no tool {name!r}."
    try:
        return str(getattr(home, name)(**arguments))
    except Exception as error:  # wrong arguments
        return f"Error: {error!r}"


# ------------------------------------------------------------------------------------------------- the second check
def recipe(task):
    """What solves a task, read from its labels: the rooms to read, and the things to set."""
    start, goal = task["start"], task["goal"]
    sets = [("set_light", room) for room in ROOMS if goal["lights"][room] != start["lights"][room]]
    sets += [("set_temperature", room) for room in ROOMS if goal["heating"][room] != start["heating"][room]]
    reads = []
    if task["kind"] == "question":
        reads = [re.search(r"in the (.+) right now", task["wish"]).group(1)]
    if task["kind"] == "warmer":  # the temperature of the room must be read before it is set
        reads = [sets[0][1]]
    return reads, sets


def second_check(result):
    """Checks a kept example once more, without the model. Returns the problem, or None if the example is good.

    The verifier looks at the home at the end. This check looks at the way: it runs the tool calls of the row again
    in a fresh home and compares them with the recipe of the task."""
    task, messages = result["task"], result["messages"]
    if [message["role"] for message in messages[:2]] != ["system", "user"] or messages[1]["content"] != task["command"]:
        return "the row does not start with the system prompt and the command"

    home = Home()
    home.reset(task["start"])
    steps, position = [], 2  # the steps: ("get_temperature", room), ("set_light", room), ...
    while position < len(messages):
        message = messages[position]
        if message["role"] != "assistant":
            return "a message of the assistant is missing"
        calls = message.get("tool_calls") or []
        if not calls:
            break
        for number, call in enumerate(calls, start=1):
            name, arguments = call["function"]["name"], call["function"]["arguments"]
            answer = messages[position + number] if position + number < len(messages) else {}
            if answer.get("role") != "tool" or answer.get("name") != name:
                return "a tool result is missing"
            output = run_tool(home, name, arguments)
            if output.startswith("Error") or output != answer["content"]:
                return "a tool result does not fit the home"
            steps.append((name, str(arguments.get("room")).strip().lower()))
        position += 1 + len(calls)
    if position != len(messages) - 1 or not messages[-1]["content"]:
        return "the final answer is missing, or it is not the last message"

    reads, sets = recipe(task)
    if [room for name, room in steps if name == "get_temperature"] != reads:
        return "a temperature was read that the task does not need, or one is missing"
    if sorted(step for step in steps if step[0] != "get_temperature") != sorted(sets):
        return "the calls that set something are not the ones of the task"
    if task["kind"] == "warmer" and steps[0][0] != "get_temperature":
        return "the temperature was set before it was read"
    if not solved(home, messages[-1]["content"], task["goal"]):
        return "the verifier said no"
    return None


# ----------------------------------------------------------------------------------------------------------- one task
def work(teacher, index, seed):
    """One task from start to end: draw it, write the text, let the teacher solve it, check the home."""
    task = draw_task(random.Random(f"{seed}:{index}"))  # the same index gives the same task in every run
    task["command"] = teacher.write_command(task, seed=index)
    if not task["command"]:
        return {"index": index, "status": "dropped", "reason": "the writer wrote nothing", "task": task, "messages": []}
    home = Home()
    home.reset(task["start"])
    messages, problem = teacher.solve(task["command"], home)
    if problem is None and not solved(home, messages[-1]["content"], task["goal"]):
        problem = "the verifier said no"
    result = {"index": index, "status": "kept", "reason": None, "task": task, "messages": messages}
    if problem is None:
        problem = second_check(result)
        problem = problem and "second check: " + problem
    if problem:
        result["status"], result["reason"] = "dropped", problem
    return result


def same_text(command):
    """Two commands are the same if they only differ in capitals, spaces, and punctuation."""
    return re.sub(r"[^a-z0-9]+", " ", command.lower()).strip()


# ------------------------------------------------------------------------------------------------------------ the Hub
CARD = """
# A smart-home assistant: conversations with tool calls

Synthetic data for fine-tuning a small language model to control a simulated smart home with three tools:
`get_temperature(room)`, `set_light(room, on)`, and `set_temperature(room, temperature)`.

## How it was made

1. Code draws a task: the state of the home at the start, a wish of the user, and the goal (the label).
2. A teacher model ({model}) writes what the user says.
3. The same teacher solves the task as an agent in a simulated home.
4. A verifier checks the home at the end. A second check compares the tool calls with the ones that the task needs.
   Only conversations that pass both are in the dataset. No two commands are the same.

## The parts

| Config | Split | Rows | Columns |
|---|---|---|---|
| `sft` | `train` | {n_train} | `messages` (system, user, assistant with `tool_calls`, tool, ...), `tools` (the JSON schemas) |
| `sft` | `validation` | {n_validation} | the same columns: conversations that are not in `train`, for the loss during the training |
| `tasks` | `train` | {n_train} | `command`, `kind`, `start`, `goal`: the tasks of the rows in `sft`, for training with rewards |
| `tasks` | `test` | {n_test} | the same columns: tasks that are not in `sft`, for the evaluation |

The kinds of tasks: {kinds}.

```python
from datasets import load_dataset

sft = load_dataset("{repo}", "sft", split="train")
validation = load_dataset("{repo}", "sft", split="validation")
test_tasks = load_dataset("{repo}", "tasks", split="test")
```
"""


def check_hub(repo, private):
    """Before the run: are we logged in, and may we write to the dataset? Creates it if it is not there."""
    from huggingface_hub import HfApi, get_token

    if get_token() is None:  # the token that "hf auth login" or login() stored, or HF_TOKEN
        raise Stop("You are not logged in to Hugging Face. Run: hf auth login  (in a notebook: from huggingface_hub import login; login())")
    api = HfApi()  # uses that token
    try:
        name = api.whoami()["name"]
        url = api.create_repo(repo, repo_type="dataset", private=private, exist_ok=True)
    except Exception as error:
        raise Stop(f"Cannot write to the dataset {repo!r} on the Hugging Face Hub. Are you logged in (hf auth login) "
                   f"with a token that may write? The error: {str(error)[:300]}") from error
    print(f"Hugging Face: logged in as {name}. The dataset will be pushed to {url}")


def push(repo, private, files, model, kinds):
    """Pushes the three tables to the Hub: the config "sft" (the default) and the config "tasks" with two splits."""
    from datasets import DatasetDict
    from huggingface_hub import DatasetCard

    sft, train_tasks, test_tasks = files["home_sft.parquet"], files["home_tasks_train.parquet"], files["home_tasks_test.parquet"]
    validation = files.get("home_sft_validation.parquet", [])
    DatasetDict({"train": sft} | ({"validation": validation} if len(validation) else {})).push_to_hub(
        repo, config_name="sft", set_default=True, private=private)
    DatasetDict({"train": train_tasks, "test": test_tasks}).push_to_hub(repo, config_name="tasks", private=private)
    print(f"pushed to https://huggingface.co/datasets/{repo}")
    try:  # the description, and which file belongs to which part: we write this ourselves, so that it is always complete
        card = DatasetCard.load(repo)
        card.data.configs = [
            {"config_name": "sft", "default": True,
             "data_files": [{"split": "train", "path": "sft/train-*"}]
                           + ([{"split": "validation", "path": "sft/validation-*"}] if len(validation) else [])},
            {"config_name": "tasks",
             "data_files": [{"split": "train", "path": "tasks/train-*"}, {"split": "test", "path": "tasks/test-*"}]},
        ]
        card.text = CARD.format(model=model, n_train=len(sft), n_validation=len(validation), n_test=len(test_tasks), kinds=kinds, repo=repo)
        card.push_to_hub(repo)
    except Exception as error:
        print("WARNING: the data is pushed, but the dataset card could not be written. Loading the dataset may fail:", str(error)[:200])


# --------------------------------------------------------------------------------------------------------------- main
def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--train", type=int, default=500, help="examples for the training (default 500)")
    parser.add_argument("--validation", type=int, default=50, help="examples for the validation during the training (default 50)")
    parser.add_argument("--test", type=int, default=50, help="tasks for the test (default 50)")
    parser.add_argument("--parallel", type=int, default=3, help="requests at the same time (default 3)")
    parser.add_argument("--out", type=Path, default=REPOSITORY / "Session_08" / "data", help="folder for the files (default Session_08/data)")
    parser.add_argument("--model", default=None, help=f"the teacher (default: OPENAI_COMPATIBLE_MODEL, or {MODEL})")
    parser.add_argument("--base-url", default=None, help="the address of the API (default: OPENAI_COMPATIBLE_BASE_URL)")
    parser.add_argument("--seed", type=int, default=42, help="other seed, other tasks")
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--max-tasks", type=int, default=None, help="stop after this many tasks (default: 10 times train + test)")
    parser.add_argument("--push-to", default=None, metavar="REPO",
                        help="push the dataset to this dataset on the Hugging Face Hub, for example your-username/home-assistant")
    parser.add_argument("--public", action="store_true", help="with --push-to: make the dataset public (default: private)")
    parser.add_argument("--thinking-off", default=None, metavar="JSON",
                        help="extra fields of the request that switch the thinking off; default: the script tries the usual ones")
    parser.add_argument("--fresh", action="store_true", help="do not continue an older run in the same folder")
    args = parser.parse_args()

    load_dotenv(REPOSITORY / ".env")  # the .env of the repository
    load_dotenv()  # or one in the folder you are in
    args.model = args.model or os.environ.get("OPENAI_COMPATIBLE_MODEL") or MODEL
    args.base_url = args.base_url or os.environ.get("OPENAI_COMPATIBLE_BASE_URL")
    needed = args.train + args.test + args.validation
    max_tasks = args.max_tasks or 10 * needed

    try:
        teacher = Teacher(args.base_url, args.model, args.max_tokens,
                          thinking_off=json.loads(args.thinking_off) if args.thinking_off else None)
        print(f"Teacher: {args.model} at {args.base_url}")
        teacher.check()
        if args.push_to:
            check_hub(args.push_to, private=not args.public)
    except Stop as stop:
        sys.exit(f"Stopped: {stop}")

    # the log: one line for every finished task. A run that was stopped continues from it.
    args.out.mkdir(parents=True, exist_ok=True)
    log_path = args.out / "home_generation_log.jsonl"
    config = {"model": args.model, "seed": args.seed}
    results = {}
    if log_path.exists() and not args.fresh:
        lines = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        if lines and lines[0].get("config") != config:
            sys.exit(f"{log_path} is from a run with other settings ({lines[0].get('config')}). Use --fresh or another --out.")
        results = {line["index"]: line for line in lines[1:] if line["status"] != "error"}  # errors are tried again
        again = 0
        for result in results.values():  # examples of an older run get the second check, too
            problem = second_check(result) if result["status"] == "kept" else None
            if problem:
                result["status"], result["reason"] = "dropped", "second check: " + problem
                again += 1
        print(f"Continuing: {len(results)} tasks are already done." + (f" {again} of them failed the second check now." if again else ""))
    elif log_path.exists():
        log_path.rename(log_path.with_name(f"home_generation_log-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"))
    if not results:
        log_path.write_text(json.dumps({"config": config}) + "\n")

    kept = sorted((result for result in results.values() if result["status"] == "kept"), key=lambda result: result["index"])
    seen = {same_text(result["task"]["command"]) for result in kept}
    todo = (index for index in range(max_tasks) if index not in results)
    errors_in_a_row, stop = 0, None

    bar = tqdm(total=needed, initial=min(len(kept), needed), desc="kept", unit="example")
    pool = ThreadPoolExecutor(max_workers=args.parallel)
    running = {}
    try:
        with log_path.open("a") as log:
            while True:
                while len(running) < args.parallel and len(kept) < needed and stop is None:
                    index = next(todo, None)
                    if index is None:
                        break
                    running[pool.submit(work, teacher, index, args.seed)] = index
                if not running:
                    break
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    index = running.pop(future)
                    try:
                        result = future.result()
                        errors_in_a_row = 0
                    except Stop as problem:
                        stop = str(problem)
                        continue
                    except Exception as error:  # this task failed: the next one may work
                        result = {"index": index, "status": "error", "reason": repr(error)[:300]}
                        errors_in_a_row += 1
                        if errors_in_a_row >= 10:
                            stop = f"10 tasks in a row failed. The last error: {result['reason']}"
                    if result["status"] == "kept":
                        text = same_text(result["task"]["command"])
                        if text in seen:
                            result["status"], result["reason"] = "duplicate", "this command exists already"
                        else:
                            seen.add(text)
                            kept.append(result)
                            bar.update(1 if len(kept) <= needed else 0)
                    results[index] = result
                    log.write(json.dumps(result, ensure_ascii=False) + "\n")
                    log.flush()
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        bar.close()
        sys.exit(f"\nInterrupted. {len(kept)} examples are saved in {log_path}. Run the same command again to continue.")
    pool.shutdown()
    bar.close()

    # ----------------------------------------------------------------------------------------------- what happened
    counts = Counter(result["status"] for result in results.values())
    print(f"\n{len(results)} tasks:", dict(counts))
    print("Kept:   ", dict(sorted(Counter(result["task"]["kind"] for result in kept).items())))
    print("Dropped:", dict(sorted(Counter(result["task"]["kind"] for result in results.values() if result["status"] == "dropped").items())))
    print("Why:    ", dict(Counter(result["reason"] for result in results.values() if result["status"] == "dropped")))
    print("Usage:  ", dict(teacher.usage))
    if stop:
        print(f"\nStopped early: {stop}\nRun the same command again to continue.")
    if not kept:
        sys.exit("No example passed. Nothing is written.")

    # ------------------------------------------------------------------------------------------ the files (as in 8.02)
    from datasets import Dataset, Features, Json, List  # here, because the import is slow

    kept = sorted(kept, key=lambda result: result["index"])[:needed]
    complete = len(kept) >= needed
    n_validation = args.validation if complete else min(args.validation, len(kept) // 10)
    kept, validation = kept[:len(kept) - n_validation], kept[len(kept) - n_validation:]  # the validation: the newest examples
    random.Random(0).shuffle(kept)
    n_test = args.test if complete else min(args.test, len(kept) // 5)
    test, train = kept[:n_test], kept[n_test:]
    if not complete:
        print(f"Only {len(train) + len(validation) + len(test)} of {needed} examples. Writing what is there: "
              f"{len(train)} for the training, {len(validation)} for the validation, {len(test)} for the test.")

    def to_task(result):
        return {key: result["task"][key] for key in ["command", "kind", "start", "goal"]}

    files = {
        "home_sft.parquet": Dataset.from_list([{"messages": result["messages"], "tools": teacher.tools} for result in train],
                                              features=Features({"messages": List(Json()), "tools": List(Json())})),
        "home_tasks_train.parquet": Dataset.from_list([to_task(result) for result in train]),
        "home_tasks_test.parquet": Dataset.from_list([to_task(result) for result in test]),
    }
    if validation:
        files["home_sft_validation.parquet"] = Dataset.from_list(
            [{"messages": result["messages"], "tools": teacher.tools} for result in validation],
            features=Features({"messages": List(Json()), "tools": List(Json())}))
    old = [args.out / name for name in files if (args.out / name).exists()]
    if old:  # never overwrite: older files move into a folder of their own
        backup = args.out / f"backup-{time.strftime('%Y%m%d-%H%M%S')}"
        backup.mkdir()
        for path in old:
            path.rename(backup / path.name)
        print(f"Older files moved to {backup}")
    for name, dataset in files.items():
        dataset.to_parquet(str(args.out / name))
        print(f"wrote {args.out / name}: {len(dataset)} rows")

    print("\nOne example:")
    for message in train[0]["messages"][1:]:
        print("  ", message)

    if args.push_to and complete:
        kinds = ", ".join(f"`{kind}` ({count})" for kind, count in sorted(Counter(result["task"]["kind"] for result in train).items()))
        push(args.push_to, not args.public, files, args.model, kinds)
    elif args.push_to:
        print(f"Not pushed: only {len(train) + len(validation) + len(test)} of {needed} examples are there. Run the same command again.")
    if stop:
        sys.exit(1)


if __name__ == "__main__":
    main()
