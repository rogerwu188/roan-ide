# Connect a computer

[中文](worker-onboarding.md) · [Back to the overview](../README.md)

Requires Python 3.10 or later and Claude Code or Codex.

## Mac

1. In your console, open **Terminals**, choose **Add terminal** and **Create install command**, then **Copy** the command.
2. On the Mac, open the Terminal app and run the copied command as a regular user without `sudo`. It looks like this.

   ```sh
   curl -fsSL 'https://YOUR-SITE/install/worker.sh' | bash -s -- --enroll 'CODE'
   ```

3. As the same user, sign in to Claude with the first command or GPT with the second.

   ```sh
   claude auth login
   codex login --device-auth
   ```

4. Return to **Terminals** and check that the computer is **Online**.

## Linux

1. In your console, open **Terminals**, choose **Add terminal** and **Create install command**, then **Copy** the command.
2. On the Linux computer, run the copied command as a regular user without `sudo`. It looks like this.

   ```sh
   curl -fsSL 'https://YOUR-SITE/install/worker.sh' | bash -s -- --enroll 'CODE'
   ```

3. As the same user, sign in to Claude with the first command or GPT with the second.

   ```sh
   claude auth login
   codex login --device-auth
   ```

4. Return to **Terminals** and check that the computer is **Online**.
