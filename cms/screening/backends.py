"""Where the screening agent's text comes from.

RegexBackend  a hand-written extractor, no language model. It is the default
              in the web app (no GPU needed) and a baseline in the experiment.
              It answers in the same tool-call format as a model, so the rest
              of the pipeline is identical.
HFBackend     an open instruction-tuned model from Hugging Face, run locally.
              Running the model on the university's own hardware keeps
              applicant data on campus instead of sending it to an outside API.
"""
import json
import re

from .tools import TOOLS

FORM_RE = re.compile(r"\b([A-Z]\d{2}-\d{6})\b")


def certificate_from(messages):
    text = next(m["content"] for m in messages if m["role"] == "tool")
    return text.replace("<certificate>", "").replace("</certificate>", "").strip()


def form_no_from(messages):
    user = next(m["content"] for m in messages if m["role"] == "user")
    m = FORM_RE.search(user)
    return m.group(1) if m else ""


def as_tool_call(name, arguments):
    return "<tool_call>\n" + json.dumps({"name": name, "arguments": arguments}) + "\n</tool_call>"


# ---------------------------------------------------------------- regex baseline
_PATTERNS = [
    # "Marks Obtained (in figures): 904    Maximum Marks: 1100"
    (re.compile(r"marks\s+obtained[^\d\n]{0,25}(\d{3,4})[^\d\n]{0,40}?maximum\s+marks[^\d\n]{0,10}(\d{3,4})", re.I), "ot"),
    # "Total Marks: 1100   Obtained Marks: 904"
    (re.compile(r"total\s+marks[^\d\n]{0,10}(\d{3,4})[^\d\n]{0,40}?obtained\s+marks[^\d\n]{0,10}(\d{3,4})", re.I), "to"),
    # table row "TOTAL      1100     935"
    (re.compile(r"^\s*(?:grand\s+)?total\s+(\d{3,4})\s+(\d{3,4})\s*$", re.I | re.M), "to"),
    # "PASS with 904 marks out of 1100"
    (re.compile(r"(\d{3,4})\s+marks\s+out\s+of\s+(\d{3,4})", re.I), "ot"),
    # "Grand Total: 935 out of 1100", "Aggregate: 904/1100"
    (re.compile(r"(?:total|aggregate|marks)[^\d\n]{0,25}(\d{3,4})\s*(?:/|out of)\s*(\d{3,4})", re.I), "ot"),
]
_OBT_LINE = re.compile(r"marks\s+obt\.?[^\d\n]{0,10}(\d{3,4})", re.I)
_TOT_LINE = re.compile(r"total\s+marks[^\d\n]{0,10}(\d{3,4})", re.I)


def extract_total_marks(text):
    """Return (obtained, total) or None. First pattern that matches wins."""
    for pattern, order in _PATTERNS:
        m = pattern.search(text)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            obtained, total = (a, b) if order == "ot" else (b, a)
            if 0 < obtained <= total:
                return obtained, total
    o, t = _OBT_LINE.search(text), _TOT_LINE.search(text)
    if o and t and int(o.group(1)) <= int(t.group(1)):
        return int(o.group(1)), int(t.group(1))
    return None


class RegexBackend:
    name = "regex-baseline"

    def generate(self, message_lists):
        outputs = []
        for messages in message_lists:
            form_no = form_no_from(messages)
            marks = extract_total_marks(certificate_from(messages))
            if marks:
                outputs.append(as_tool_call("record_extracted_marks", {
                    "application_id": form_no, "exam": "HSSC", "obtained": marks[0], "total": marks[1]}))
            else:
                outputs.append(as_tool_call("flag_for_review", {
                    "application_id": form_no, "reason": "Total marks could not be found on the certificate"}))
        return outputs


# ---------------------------------------------------------------- Hugging Face
def render_prompt(tokenizer, messages, tools=TOOLS):
    """Use the model's own chat template with real tool-calling messages when it supports
    them; otherwise describe the tools in plain text and put the tool output in a user turn."""
    tool_text = next(m["content"] for m in messages if m["role"] == "tool")
    try:
        prompt = tokenizer.apply_chat_template(messages, tools=tools, tokenize=False,
                                               add_generation_prompt=True)
        if tool_text in prompt:
            return prompt, "tool_template"
    except Exception:
        pass
    described = "\n".join(
        f"- {t['function']['name']}: {t['function']['description']} "
        f"Arguments: {json.dumps(t['function']['parameters']['properties'])}" for t in tools)
    plain = []
    for m in messages:
        if m["role"] == "system":
            plain.append({"role": "system", "content": m["content"] + "\n\nAvailable tools:\n" + described +
                          '\nTo call a tool, reply with JSON: {"name": <tool name>, "arguments": {...}}'})
        elif m["role"] == "assistant" and m.get("tool_calls"):
            continue
        elif m["role"] == "tool":
            plain.append({"role": "user", "content": "The tool get_uploaded_document returned:\n" + m["content"]})
        else:
            plain.append({"role": m["role"], "content": m["content"]})
    return tokenizer.apply_chat_template(plain, tokenize=False, add_generation_prompt=True), "plain_template"


class HFBackend:
    """Greedy decoding (no sampling) so every run gives the same answers."""

    def __init__(self, model_name, batch_size=16, max_new_tokens=160, device=None, progress=True):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        self.model_name = model_name
        self.name = model_name.split("/")[-1]
        self.batch_size = batch_size
        self.max_new_tokens = max_new_tokens
        self.progress = progress
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.tokenizer = AutoTokenizer.from_pretrained(model_name)
        self.tokenizer.padding_side = "left"
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token
        dtype = torch.float16 if self.device == "cuda" else torch.float32
        try:
            self.model = AutoModelForCausalLM.from_pretrained(model_name, dtype=dtype)
        except TypeError:                       # older transformers
            self.model = AutoModelForCausalLM.from_pretrained(model_name, torch_dtype=dtype)
        self.model.to(self.device).eval()
        self.prompt_formats = []

    def generate(self, message_lists):
        prompts = []
        self.prompt_formats = []
        for messages in message_lists:
            p, fmt = render_prompt(self.tokenizer, messages)
            prompts.append(p)
            self.prompt_formats.append(fmt)
        outputs = [None] * len(prompts)
        order = sorted(range(len(prompts)), key=lambda i: len(prompts[i]))
        batches = range(0, len(order), self.batch_size)
        if self.progress:
            try:
                from tqdm.auto import tqdm
                batches = tqdm(batches, desc=self.name)
            except ImportError:
                pass
        for start in batches:
            idx = order[start:start + self.batch_size]
            enc = self.tokenizer([prompts[i] for i in idx], return_tensors="pt", padding=True,
                                 add_special_tokens=False).to(self.device)
            with self.torch.no_grad():
                gen = self.model.generate(**enc, max_new_tokens=self.max_new_tokens, do_sample=False,
                                          temperature=None, top_p=None, top_k=None,
                                          pad_token_id=self.tokenizer.pad_token_id)
            texts = self.tokenizer.batch_decode(gen[:, enc["input_ids"].shape[1]:], skip_special_tokens=True)
            for i, t in zip(idx, texts):
                outputs[i] = t.strip()
        return outputs

    def close(self):
        import gc
        del self.model
        gc.collect()
        if self.device == "cuda":
            self.torch.cuda.empty_cache()
