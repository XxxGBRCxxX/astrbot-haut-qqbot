// 好友 / 群 批量清理工具（**默认只看不删**）
//
// 为什么默认 dry-run：删好友、退群都不可逆，也不能批量恢复。
// 这个脚本要你先看清"会删掉谁、会退出哪些群"，再自己加 --confirm 执行。
//
// 它同样**不登录 QQ**：需要本地已跑着一个 OneBot 实现（NapCat / Lagrange.OneBot），
// 脚本通过它的 HTTP API 列出名单、执行操作。
//
// 用法（建议顺序）：
//   node qq-cleanup.mjs                        # 只看：列出好友与群，导出备份 JSON
//   node qq-cleanup.mjs --keep-group 123456    # 只看，并标出要保留的群
//   node qq-cleanup.mjs --confirm              # 真的删（先自动再导出一份备份）
//
// 环境变量：ONEBOT_API（默认 http://127.0.0.1:3001）、TOKEN（access_token）

import { writeFileSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';

const API = (process.env.ONEBOT_API || 'http://127.0.0.1:3001').replace(/\/+$/, '');
const TOKEN = process.env.TOKEN || '';
const args = process.argv.slice(2);
const confirm = args.includes('--confirm');
const keepGroups = new Set(
  args
    .map((a, i) => (a === '--keep-group' ? args[i + 1] : null))
    .filter(Boolean)
    .map(String),
);

async function callApi(action, params = {}) {
  const res = await fetch(`${API}/${action}`, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      ...(TOKEN ? { authorization: `Bearer ${TOKEN}` } : {}),
    },
    body: JSON.stringify(params),
  });
  if (!res.ok) throw new Error(`${action}: HTTP ${res.status}`);
  const json = await res.json();
  if (json.status === 'failed' || json.retcode !== 0) {
    throw new Error(`${action} 返回失败：${json.message || json.wording || json.retcode}`);
  }
  return json.data;
}

function stamp() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
}

async function main() {
  console.log(`OneBot API：${API}${TOKEN ? '（带 token）' : ''}`);
  console.log(confirm ? '模式：**执行删除**（--confirm）' : '模式：只看不删（dry-run）\n');

  const friends = await callApi('get_friend_list');
  const groups = await callApi('get_group_list');

  console.log(`好友 ${friends.length} 个：`);
  for (const f of friends) console.log(`  ${String(f.user_id).padEnd(12)} ${f.remark || f.nickname || ''}`);

  console.log(`\n群 ${groups.length} 个：`);
  for (const g of groups) {
    const keep = keepGroups.has(String(g.group_id));
    console.log(`  ${String(g.group_id).padEnd(12)} ${g.group_name || ''}${keep ? '   [保留]' : ''}`);
  }

  // 先落一份备份：万一删错了，至少还有名单
  const dir = join(process.cwd(), 'backup');
  mkdirSync(dir, { recursive: true });
  const backup = join(dir, `qq-backup-${stamp()}.json`);
  writeFileSync(backup, JSON.stringify({ friends, groups, keepGroups: [...keepGroups] }, null, 2), 'utf8');
  console.log(`\n名单已备份：${backup}`);

  if (!confirm) {
    console.log('\n没有 --confirm，什么都没删。确认无误后再加 --confirm 执行。');
    return;
  }

  console.log('\n开始执行……');

  let removedFriends = 0;
  for (const f of friends) {
    try {
      await callApi('delete_friend', { user_id: f.user_id });
      removedFriends++;
      console.log(`  已删好友 ${f.user_id}`);
    } catch (e) {
      console.log(`  删好友失败 ${f.user_id}：${e.message}`);
    }
  }

  let quitGroups = 0;
  for (const g of groups) {
    if (keepGroups.has(String(g.group_id))) {
      console.log(`  跳过群 ${g.group_id}（保留）`);
      continue;
    }
    try {
      await callApi('set_group_leave', { group_id: g.group_id });
      quitGroups++;
      console.log(`  已退出群 ${g.group_id}`);
    } catch (e) {
      console.log(`  退群失败 ${g.group_id}：${e.message}`);
    }
  }

  console.log(`\n完成：删好友 ${removedFriends}/${friends.length}，退群 ${quitGroups}/${groups.length}`);
  console.log(`备份在 ${backup}`);
  console.log('提示：这类操作不可逆；如果只是想清静，把群设置成「免打扰」比退群安全得多。');
}

main().catch((e) => {
  console.error('出错：', e.message);
  console.error('检查：OneBot 实现是否在跑、ONEBOT_API 端口对不对、TOKEN 是否一致。');
  process.exitCode = 1;
});
