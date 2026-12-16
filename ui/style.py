"""Look and feel of the Streamlit app: CSS, header and progress bar (static HTML only)."""

import streamlit as st

CSS = """
<style>
.block-container {padding-top: 2rem; max-width: 1150px;}
.op-hero {background: linear-gradient(120deg, #7C2D12, #C2410C 60%, #EA8A2F); color: #fff;
          padding: 1.4rem 1.8rem; border-radius: 1rem; margin-bottom: 1rem;}
.op-hero h1 {color: #fff; margin: 0; padding: 0; font-size: 2rem;}
.op-hero p {margin: .3rem 0 0; opacity: .92;}
.op-steps {display: flex; gap: .5rem; margin-bottom: 1.2rem;}
.op-step {flex: 1; text-align: center; padding: .5rem; border-radius: .6rem; font-size: .9rem;
          background: #F6EDE1; color: #8A7866;}
.op-step.done {background: #DCEFD9; color: #1F5F2A;}
.op-step.now {background: #C2410C; color: #fff; font-weight: 600;}
div[data-testid="stMetric"] {background: #fff; border: 1px solid #EBDDCB; border-radius: .8rem;
                             padding: .7rem 1rem;}
/* Arabic text lays out right-to-left, English left-to-right. */
textarea, input, div[data-testid="stAlert"] p {unicode-bidi: plaintext; text-align: start;}
</style>
"""

STEPS = ["1 · Request", "2 · Checks & customer", "3 · Owner approval", "4 · Execution"]


def header() -> None:
    st.markdown(CSS, unsafe_allow_html=True)
    st.markdown(
        '<div class="op-hero"><h1>OrderPilot AI</h1>'
        "<p>Checks every home-kitchen order before you promise it. "
        "Nothing is reserved without the owner's approval. All data is synthetic.</p></div>",
        unsafe_allow_html=True,
    )


def current_step(result: dict | None) -> int:
    if result is None:
        return 0
    if result.get("interrupted"):
        gate = (result.get("interrupt") or {}).get("gate")
        return 2 if gate == "owner_approval" else 1
    return 3


def progress(result: dict | None) -> None:
    now = current_step(result)
    cells = "".join(
        f'<div class="op-step {"done" if i < now else "now" if i == now else ""}">{label}</div>'
        for i, label in enumerate(STEPS)
    )
    st.markdown(f'<div class="op-steps">{cells}</div>', unsafe_allow_html=True)
