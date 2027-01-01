"""Messages shared between the self-hosted setup page and the migration command."""
MESSAGES = {
    "pending": (
        "尚未切换。请在新服务器上运行 sudo roan-self move，核对数据后再确认。",
        "Waiting for migration. Run sudo roan-self move on the new server and review the totals before confirming.",
        "전환 대기 중입니다. 새 서버에서 sudo roan-self move 실행 후 합계를 확인하세요.",
        "Pendiente de traslado. Ejecuta sudo roan-self move en el nuevo servidor y revisa los totales antes de confirmar.",
        "まだ切り替えていません。新しいサーバーで sudo roan-self move を実行し、データを照合してから確定してください。"),  # i18n-skip
    "summary": (
        "任务 {}，成员 {}，文件 {}，Token {}，凭证 {}，逐条核对摘要 {}",
        "Tasks {}, members {}, files {}, tokens {}, receipts {}, verified ledger digest {}",
        "작업 {}, 회원 {}, 파일 {}, 토큰 {}, 전표 {}, 대조한 원장 해시 {}",
        "Tareas {}, miembros {}, archivos {}, tokens {}, comprobantes {}, resumen del registro verificado {}",
        "タスク {} 件、メンバー {} 名、ファイル {} 件、Token {}、証憑 {} 件、照合済みの台帳ダイジェスト {}"),  # i18n-skip
    "confirm": (
        "确认 {} → {} 请运行 sudo roan-self move --confirm。停止接单后会等在跑的任务结束。取消用 sudo roan-self move --cancel。",
        "Run sudo roan-self move --confirm to switch {} → {}. New submissions pause while running jobs finish. Cancel with sudo roan-self move --cancel.",
        "{} → {} 전환은 sudo roan-self move --confirm 실행. 새 작업을 중지하고 실행 중인 작업이 끝날 때까지 기다립니다. 취소는 sudo roan-self move --cancel 실행.",
        "Para pasar de {} a {}, ejecuta sudo roan-self move --confirm. Se pausa la recepción hasta que terminen las tareas activas. Cancela con sudo roan-self move --cancel.",
        "{} → {} の切り替えを確定するには sudo roan-self move --confirm を実行してください。新規受付を停止し、実行中のタスクの完了を待ちます。取り消すには sudo roan-self move --cancel を実行してください。"),  # i18n-skip
    "switching": (
        "正在切换站点，请稍后重试。", "Switching sites. Please try again shortly.",
        "사이트 전환 중입니다. 잠시 후 다시 시도하세요.", "El sitio está cambiando. Inténtalo de nuevo en unos instantes.",
        "サイトを切り替えています。しばらくしてからもう一度お試しください。"),  # i18n-skip
    "waiting": (
        "原站已暂停接单，正在等运行中的任务结束。", "New submissions paused. Waiting for running jobs.",
        "새 작업 접수를 중지했습니다. 실행 중인 작업이 끝날 때까지 기다립니다.",
        "Se pausaron los pedidos nuevos. Esperando a que terminen las tareas en curso.",
        "旧サイトで新規受付を停止しました。実行中のタスクの完了を待っています。"),  # i18n-skip
    "done": (
        "已切换到 https://{}。请在 IDE 中改用此地址并重新登录。未自动重连的终端请执行对应命令后重启工位。",
        "Moved to https://{}. Sign in again at this address in the IDE. For disconnected workers run the matching command and restart the worker.",
        "https://{} 으로 이전했습니다. IDE에서 이 주소로 다시 로그인하세요. 연결되지 않은 단말에서 해당 명령을 실행하고 작업자를 다시 시작하세요.",
        "Traslado a https://{} completado. Vuelve a iniciar sesión en el IDE con esta dirección. En cada terminal sin conexión ejecuta el comando indicado y reinicia el agente.",
        "https://{} に移行しました。IDE でこのアドレスに再ログインしてください。自動で再接続しない端末では、該当するコマンドを実行してワークスロットを再起動してください。"),  # i18n-skip
    "retry": (
        "搬迁未完成。请核对两站版本、域名和证书，重试原命令。切换结果不明时请勿手动启用新站。",
        "Migration incomplete. Check versions, domains and certificates and retry the same command. Do not enable the new site manually.",
        "이전이 완료되지 않았습니다. 버전, 도메인, 인증서를 확인하고 다시 실행하세요. 새 사이트를 직접 켜지 마세요.",
        "Traslado incompleto. Revisa versiones, dominios y certificados y repite el comando. No actives el nuevo sitio manualmente.",
        "移行が完了していません。両サイトのバージョン、ドメイン、証明書を確認して同じコマンドを再実行してください。結果が不明な場合は新サイトを手動で有効にしないでください。"),  # i18n-skip
    "cancel": (
        "已取消，激活码已失效，原站继续运行。", "Cancelled. Code revoked. Original site stays active.",
        "취소했습니다. 코드가 만료되었으며 기존 사이트는 계속 운영됩니다.", "Cancelado. Código revocado. El sitio original sigue activo.",
        "取り消しました。コードは無効になり、旧サイトは引き続き稼働します。"),  # i18n-skip
}


def words(lang, key, *args):
    langs = ("zh", "en", "ko", "es", "ja")
    return MESSAGES[key][langs.index(lang if lang in langs else "en")].format(*args)
