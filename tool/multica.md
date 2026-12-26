請使用 AI Task Runner 執行這個 Issue。把 Issue 的完整需求寫入 UTF-8 Goal 檔，
再用 PowerShell 執行以下命令。任務的實作與驗證交給 Runner。

$runner = 'C:\Users\kevin\ai-task-runner2\ai-task-runner'
python "$runner\ai_task_runner.py" `
  --project-root '[目標專案絕對路徑]' `
  --goal-file '[Goal 檔絕對路徑]' `
  --workflow "$runner\runner\assets\workflows\ralphy_ai_validate.yaml" `
  --stage-retries -1

Runner 結束後，回報退出碼和驗證結果。如果任務中斷，先確認原程序已停止，
再用相同參數加上 --resume 續跑。請勿為同一任務啟動第二份 Runner。
