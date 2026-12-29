# Private prompts

This repository is public, so the service's real prompts are not in it. Put them here as `prompts.json`. Git and
the Docker image ignore every file in this folder except this one.

```json
{
  "base_prompt": "Rules for every generation",
  "modules": [
    { "slug": "people", "title": "Name", "trigger_condition": "When it applies", "content": "Instructions" }
  ]
}
```

- A new database starts with these prompts, and **Admin > Settings > Prompts > Reset prompts** restores them. Without the file, Reset prompts
  changes nothing.
- On every start, a built-in prompt nobody changed is replaced by the one in this file, and missing modules are added.
  Prompts changed in Admin are kept.
- Without the file the generic built-in prompts apply and the log says `private_prompts_file_missing`.
- A file that is not valid stops the start.

`PROMPTS_FILE` in `.env` can point to another path.
