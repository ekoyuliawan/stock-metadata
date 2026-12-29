import os

# Before any app import: tests never read the private prompts of the computer that runs them.
os.environ["PROMPTS_FILE"] = ""
