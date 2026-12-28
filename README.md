# ci-rules

Reusable CI workflows and generic test orchestration rules.

各 repo 共用的測試規則。這裡只有通用程式與合成樣本；任何專案的資料、檔名、執行紀錄或秘密都不應出現在本 repo。

## 規則

| 事件 | 執行內容 |
| --- | --- |
| Draft PR | 不跑 |
| PR → `main` | 全部測試 |
| PR → `next` | v1 全部測試（尚無 selector，見下方） |
| push 到 `main`／`next`（合併後） | 單一 job 一律全部；分組時，內容相同且查得到可信的完整成功證據才省略，否則全部 |
| 其他事件或其他 base | 全部測試 |
| `pull_request_target`、`workflow_run` 等特權觸發 | 拒絕執行 |

- 同一 PR 的新推送會取消舊的執行；其他事件互不取消。
- 完整模式沒有任何篩選輸入，並會核對「跑過的＝全部」。
- 只有每個項目都明確回報 `passed` 才算通過。略過、取消、缺結果、零測試都不算。
- 測試檔由 git 追蹤的檔案依樣式展開，同樣內容必得同樣結果。新增的測試檔會自動納入；若沒有任何項目涵蓋它，直接失敗並列出檔名。
- 相對於 base，既有項目不可移除、不可由 `small` 改成 `long`、不可拿掉報告、不可放寬略過數，樣式也不可縮小。
- 歷史紀錄只在分組時使用，只存在呼叫端 repo 的 artifact，只能用來排序、分組，或把上次失敗的項目加回來。

## 使用方式

1. 複製 [`examples/ci.yml`](examples/ci.yml) 到 `.github/workflows/ci.yml`。
2. 依 [`examples/test-rules.json`](examples/test-rules.json) 建立 `.github/test-rules.json`（路徑固定）。
3. 分支保護：`main` 必要檢查設為 `test-rules / gate-main`，`next` 設為 `test-rules / gate-next`。

觸發條件必須包含 `ready_for_review`。GitHub 會把被略過的必要檢查當成通過，少了它，draft 轉正式時就不會真的測。

PR 若從 `next` 改指向 `main`，需要新推送或重開 PR 才會產生 `gate-main`；在那之前舊的 `gate-next` 不會放行。

### Workflow 介面

呼叫端需給 `contents: read` 與 `actions: read`，不接受 secrets。`actions: read` 只有分組時的判斷 job 會拿到；會執行測試的 job，包括單一 job，只有 `contents: read`。單一 job 用不到它，但同一份 workflow 內宣告了，呼叫端仍需列出。

| 輸入 | 預設 | 說明 |
| --- | --- | --- |
| `max-groups` | `1` | `1` 用單一 job；`2`–`20` 是平行測試 job 上限 |
| `timeout-minutes` | `30` | 每個測試 job 的時限 |
| `python-version`／`node-version` | 空 | 留空就用 runner 內建版本 |

| 情況 | `max-groups: 1` | 分組（實際 N 組） |
| --- | --- | --- |
| 要跑測試 | 1 個 job | N + 2 個 job（判斷、N 組測試、核對） |
| 合併後內容相同且有證據 | 1 個 job（照樣全部重測） | 1 個 job（只比對） |
| Draft | 0 | 0 |

單一 job 就是一般的全套測試：只看測試程序的結束碼，不產生證據，也不省略重測，因為測試與判定在同一台機器上。需要省略重測就用分組，判定會在沒有跑過測試的獨立 job 進行。

測試跑在 `ubuntu-24.04`；分組時的判斷與核對跑在 `ubuntu-slim`。

### Manifest

`setup` 是測試前依序執行的指令。`inventory` 是「哪些檔案算測試檔」的樣式，請寫寬一點，它負責抓出漏掉的檔案。`units` 是**全部**測試的清單：

| 欄位 | 必填 | 說明 |
| --- | --- | --- |
| `id` | 是 | 英數與 `._/-` |
| `kind` | 是 | `small` 一定跑；`long` 日後可被挑選 |
| `command` | 是 | 參數陣列，不經 shell |
| `files` | 否 | 檔案樣式。`command` 需有一個 `{files}`（一次帶入全部檔案）或 `{file}`（每個檔案各成一個項目，可分到不同組） |
| `covers` | 否 | 指令自己會找測試檔時，用樣式宣告它涵蓋哪些檔案；與 `files` 擇一 |
| `report` | 否 | 指令產生的 JUnit XML，可在 `command` 用 `{report}` 帶入；用 `{file}` 時每個檔案會有各自的檔名。沒有它仍可通過，但不能成為省略重測的證據 |
| `max_skips` | 否 | 每個項目允許略過的測試數，預設 `0`；有任何略過就不會成為證據 |
| `timeout_minutes` | 否 | 每個項目的時限，`small` 預設 10，`long` 預設 30 |
| `hints` | 否 | 原樣交給 selector 的資料 |

樣式支援 `*`、`?`（不跨資料夾）與 `**`（跨任意層）。樣式沒有對到任何檔案、或 `inventory` 內有檔案沒被任何 `files`／`covers` 涵蓋，都視為錯誤：這時「全跑」其實會漏測，所以不放行。`covers` 是呼叫端的宣告，指令是否真的跑到那些檔案無法代為驗證；能用 `files` 就用 `files`。

## Selector 介面（v1 不含）

v1 不收錄 selector，PR → `next` 一律全跑（`selector_unavailable`）。以下是預留給後續版本 `rules/selector.py` 的介面。

以 `python3 -I rules/selector.py` 執行：stdin 收 request、stdout 回 response，60 秒內以 0 結束。它拿不到 token，也看不到呼叫端的 checkout。

```json
{
  "schema": 1,
  "tree": "<測試內容的 git tree>",
  "base_tree": "<base 的 git tree>",
  "changed_files": [{"path": "web/app.js", "status": "M"}],
  "units": [{"id": "browser", "hints": {"paths": ["web/"]}}]
}
```

```json
{
  "schema": 1,
  "request_digest": "<stdin 原始位元組的 SHA-256>",
  "decision": "select",
  "selected": ["browser"],
  "accounted_files": ["web/app.js"]
}
```

`status` 為 `A`、`M` 或 `D`，改名會拆成 `D` 與 `A`。`accounted_files` 列出 selector 確定理解其影響的檔案，必須與變更檔案完全相同，否則全跑。回覆多欄位、少欄位、雜湊不符、出現未知 id、`decision` 不是 `select`、逾時或失敗，也都全跑。Manifest 或 `.github/` 有變更時不會詢問 selector。

## 省略重測的證據（僅分組）

證據是同 repo PR 執行中 gate job 的步驟名稱與結論，由 GitHub 平台記錄，不是測試能寫入的檔案。下列條件須全部成立：

- git tree 相同，規則版本、呼叫端 workflow 路徑與語言版本也相同
- 7 天內、非 fork、整次執行成功
- 完整模式，且每個項目都有報告、零略過

查不到、權限不足或格式不符，一律重測。

能推送呼叫端 repo 分支的人屬於信任範圍：他們可以改寫 workflow，這套規則無法防止。fork 的執行永遠不會被當成證據。整份 workflow 被刪除時，也只能靠分支保護擋下。

## 版本

| 名稱 | 意義 |
| --- | --- |
| `v1.0.0` | 固定版本，發布後不移動 |
| `v1` | 目前穩定版，經審查後才移動 |
| `v1-next` | 試用版 |

Workflow 會取回與自己同一個 commit 的 `rules/`，不會混用版本。

## 開發

只需要 Python 3.12 以上與 git：

```bash
python3 -m unittest discover -s tests -t . -v
```
