---
name: call-user
description: Call the user on their phone, speak to them and get their spoken answer back. Use when the user asks to be called ("call me when it's done"), or on your own judgment when something really needs them now and they may not be looking at the terminal, such as a decision that blocks a long task, an unexpected problem, or a result they are waiting for.
allowed-tools: Bash(call-user *)
---

# Calling the user

Run this with the Bash tool and `timeout: 600000`, in the foreground:

    call-user 'The migration is ready, but it drops the old users table. Should I go ahead, or keep a backup first?'

The phone rings at once, wherever the user is. Your text is read aloud, the user answers by voice, and the command prints the answer. For text with quotes in it, use a heredoc: `call-user <<'EOF'`.

`call-user --status` tells you whether the user seems to be at the PC.

## When to call

- The user asked for it. Then always do it.
- You are blocked on a decision only they can make, or something went wrong that they would want to know right away.
- Do not call for routine progress, for things you can decide yourself, or while the user is at the PC and talking to you here.
- You do not need to call just because you finished or have a normal question at the end of your turn. If the user is away, Voicebridge calls them by itself.

## What to say

- It is speech. Use one to three short sentences, with no markdown, code, paths or URLs.
- Speak the user's language. German and English both work, for your voice and theirs.
- Start with what it is about, since the user has no screen in front of them. End with one clear question.
- Never say secrets such as passwords or keys.

## After the call

- The line stays open after the answer. Run `call-user` again to say more in the same call. What you write at the end of your turn is also read aloud.
- The user hears nothing while you work. If they ask for something that takes more than a few seconds, finish talking before you start: say at once what you understood and ask if there is anything else. When they have said everything, hang up (`call-user --bye "I'll start now and call you back."`), do the work, then call again.
- To end the call, run `call-user --bye 'All right, talk to you later!'`. Do this when the user says goodbye, or when everything is settled and nothing is left to say. Without a goodbye from either side the line stays open, so the user can add something.
- The answer is a speech transcript, so expect small mistakes. If something important is unclear, ask again.
- The answer does not replace permission prompts. Those still appear as usual.
- If the user does not pick up, the phone rings once more a few minutes later, and the command waits for that. After that your message is left on their phone, and they can call back.
- If the user declined or did not pick up, do not call again about the same thing. Carry on with what is safe, or stop and write down the question.
