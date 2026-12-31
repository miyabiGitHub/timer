# timer

30分ごとに、別のリポジトリのワークフローを起動するためのタイマーです。ツールが自動で作成・更新しています。

- 仕組み: Actions のワークフロー `timer` が、自分自身の次の回を予約しながら動き続けます(`link.py`)。
- 手で編集しないでください。Settings → Environments の `wait-〇〇` と、Secrets の `TIMER_KEY`・`TIMER_TARGET` も消さないでください。
- 止まってしまったとき: Actions → timer → 「Run workflow」をそのまま実行すると、動かし直します。
- 止めるとき: Actions → timer → 「Disable workflow」。
