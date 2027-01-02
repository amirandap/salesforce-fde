# Development

[← Back to the README](../README.md)

## Development

```bash
pip install -e '.[dev]'
pytest
python -m evals.run
```

The evals ask the server real questions against the sample records in `evals/` and check which records come back. Each case is one line in `evals/cases/`. Every tool and every prompt needs at least one or the tests fail.

Seven suites need a model: `call_notes` reads notes, `customer_email` and `support_email` read emails, `deal_note` writes the opening of a note, `crm_question` answers questions, `case_triage` sorts cases and `tool_choice` picks the tool for a question. By default they use the answers in `evals/answers/`, so they cost nothing. Those answers were written by hand. They test what the code does with an answer, not how good the model is. To ask the real one:

```bash
export MODEL_ID=us.anthropic.claude-opus-5-5 MODEL_INPUT_PRICE=4.4 MODEL_OUTPUT_PRICE=22
python -m evals.run --live                  # add --save-answers to replace the answers written by hand
```

Prompts live in `src/salesforce_fde/prompts/`, one file per version. Changing one makes its saved answers stale, and the evals fail until they are recorded again.
