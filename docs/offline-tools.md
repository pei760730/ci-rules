# 離線工具

`rules/preview.py` 與 `rules/record.py` 只供離線使用。沒有任何 workflow 讀取或執行它們：每次執行仍照原本的規則規劃與測試，不會因此少跑任何測試，也不需要任何權限或 token。

需求：Python 3.12 以上、git 2.38 以上，只用標準函式庫。

## 推之前先看：preview

在本機 clone 上回答「這個分支開 PR 會跑什麼、為什麼」。只看已提交的內容；不執行任何指令，也不改動被查看的 repo。

```bash
python3 rules/preview.py REPO main --groups 4
```

| 參數 | 意義 |
| --- | --- |
| `REPO` | 本機 clone，其 `HEAD` 視為 PR 的 head |
| `main` | PR 的目標分支；base 取本機的 `origin/<分支>`，沒有才用本機分支。先 `git fetch` |
| `--groups N` | 呼叫端 workflow 的 `max-groups`，預設 1。填錯，原因就會錯 |
| `--revision REV` | 指定要合入的 commit，取代上面的 base |
| `--unit ID` | 只列這個項目，並印出完整指令，可直接複製重跑。可重複 |
| `--json` | 輸出資料而非文字 |

輸出包含：全部或選測、項目數與 job 數、原因與一句說明、setup 與每個項目的指令。

| 結束碼 | 意義 |
| --- | --- |
| 0 | 會開始測試 |
| 1 | 會在測試開始前失敗（與 base 衝突、manifest 遺失或格式錯誤、既有測試被縮減、有測試檔沒有任何項目涵蓋），訊息與規劃步驟相同 |
| 2 | 無法回答（找不到 base、歷史不足以合併） |

## 一次執行的紀錄與相同內容判定：record

純函式，不讀寫檔案、不連網。紀錄只含項目 id、狀態、數量、秒數，以及 plan 與結果檔原有的欄位；不含檔名、指令或輸出。紀錄存在哪裡、誰可以讀，接入時才決定。

```python
import sys
sys.path.insert(0, "rules")
import record

# 一次跑完之後：plan 是規劃結果，results 是各組結果檔的內容（依組別順序）。
done = record.build(plan, results, rules_tree, settings, environment, base_tree, event_sha, checkout_sha)

# 之後要判斷另一次執行是否為相同工作：
current = record.subject(new_plan, rules_tree, settings, environment, base_tree)
same, reason = record.same_content(record.load(saved_bytes), current)
```

| 參數 | 意義 |
| --- | --- |
| `rules_tree` | 本 repo 當時的 git tree id |
| `settings` | `workflow_path`、`python_version`、`node_version`，與 plan 綁定的相同 |
| `environment` | 呼叫端能陳述的執行環境，例如映像版本；空的視為未知 |
| `base_tree` | plan 比對的 base 的 tree id；沒有則為 `None` |
| `event_sha` | 事件指名的 commit（`GITHUB_SHA`）；不知道則為 `None` |
| `checkout_sha` | 測試實際執行所在的 commit，由工作目錄自己讀出（`git rev-parse HEAD`），不可從事件抄來；不知道則為 `None` |

`same` 為 `True` 的唯一情況：紀錄是全部項目都明確通過的完整執行，實際測的就是事件指名的 commit，而且 tree、測試清單、規則版本、設定、環境、base 全部相同。其餘一律 `False`，意思是照常跑全部；`reason` 說明差在哪裡（例如 `tree_differs`、`environment_unknown`、`record_not_passed`）。

事件指名的 commit 與實際測的 commit 分開記、分開比。PR 事件指名的是 head 併入 base 的合併結果；如果那次執行 checkout 的是 PR head，測到的就不是那個合併結果。base 前進而 head 不變時，合併結果也會跟著變。因此：

| `reason` | 意義 |
| --- | --- |
| `checkout_unknown` | 紀錄沒有說明事件指名或實際測的 commit，不能當證據 |
| `checkout_not_event` | 實際測的不是事件指名的 commit（例如測了 PR head 而非合併結果），不能當任何合併結果已通過的證據 |
| `tree_differs` | 測過的內容與現在要測的不同。即使 head 的 commit 相同，base 前進後的合併結果也是另一份內容 |

紀錄只陳述發生過一次的事。依賴時間、網路或未固定版本下載的測試，相同內容不保證相同結果。
