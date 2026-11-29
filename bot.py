"""プロスピA Vロード 自動代行 Discord Bot — 販売用最小構成

スラッシュコマンド (管理者のみ):
    /販売パネル     販売パネルを設置
    /新規発行       新規アカウント作成 → 引き継ぎ情報を DM

顧客は一切スラッシュコマンドを使いません。
販売パネルのボタン → 引き継ぎ入力 → 自動代行開始 → DM に進捗配信。
停止・状況確認も DM 内のボタンだけで完結します。
"""
from __future__ import annotations

import asyncio
import logging
import logging.handlers
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import LOG_FILE, env, load_env
from storage import Account, AccountStore
from vroad_runner import VroadRunner, VroadStatus

load_env()

TOKEN = env("DISCORD_TOKEN")
DISCORD_GUILD_ID = int(env("DISCORD_GUILD_ID", "0") or "0")
LOG_LEVEL = env("LOG_LEVEL", "INFO")

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    handlers=[
        logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5_000_000,
                                             backupCount=5, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("vroad_bot")


intents = discord.Intents.default()
intents.message_content = False


class VroadBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(command_prefix="!", intents=intents)
        self.store = AccountStore()
        self.statuses: dict[int, dict[str, VroadStatus]] = {}
        self.signup_lock = asyncio.Lock()
        self.takeover_lock = asyncio.Lock()

    def get_status(self, uid: int, login_id: str) -> VroadStatus | None:
        return self.statuses.get(uid, {}).get(login_id)

    def set_status(self, uid: int, login_id: str, st: VroadStatus) -> None:
        self.statuses.setdefault(uid, {})[login_id] = st

    def running_statuses(self, uid: int) -> dict[str, VroadStatus]:
        return {lid: s for lid, s in self.statuses.get(uid, {}).items() if s.running}

    async def setup_hook(self) -> None:
        self.add_view(SalesPanel())
        if DISCORD_GUILD_ID:
            guild = discord.Object(id=DISCORD_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        log.info("slash commands synced")


bot = VroadBot()


async def _send_or_dm(interaction: discord.Interaction, content: str,
                       ephemeral: bool = True) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(content, ephemeral=ephemeral)
    except discord.HTTPException as e:
        log.warning("send fail: %s", e)


def _is_admin(interaction: discord.Interaction) -> bool:
    """管理者権限 (サーバー所有者 or Administrator 権限) 持ちか判定。
    default_permissions だけではオーバーライドされるケースがあるので関数内で再チェック。"""
    if interaction.guild is None:
        return False
    perms = getattr(interaction.user, "guild_permissions", None)
    if perms is None:
        return False
    return perms.administrator


PRICE_PER_RANK = 250
PRICE_PER_10_LAPS = 550
MAX_LAPS = 10000


def _price_for_laps(laps: int) -> int:
    return ((laps + 9) // 10) * PRICE_PER_10_LAPS


TEAM_NAMES = {
    1: "読売ジャイアンツ", 2: "阪神タイガース", 3: "中日ドラゴンズ",
    4: "横浜DeNAベイスターズ", 5: "広島東洋カープ", 6: "東京ヤクルトスワローズ",
    7: "北海道日本ハムファイターズ", 8: "東北楽天ゴールデンイーグルス",
    9: "埼玉西武ライオンズ", 10: "千葉ロッテマリーンズ",
    11: "オリックス・バファローズ", 12: "福岡ソフトバンクホークス",
}


def _build_lap_takeover_modal(default_laps: int, use_energy: bool,
                               product_label: str) -> type:
    class LapTakeover(discord.ui.Modal, title=f"引き継ぎ入力 ({product_label})"):
        inheritance_id = discord.ui.TextInput(
            label="引き継ぎコード (trans_cd, 8 文字)",
            placeholder="例: 4ghszm7k",
            required=True, min_length=4, max_length=16,
        )
        password = discord.ui.TextInput(
            label="引き継ぎパスワード",
            placeholder="データ引き継ぎ設定で設定したパスワード",
            required=True, min_length=4, max_length=64,
        )
        laps = discord.ui.TextInput(
            label="周回数 (10単位)", placeholder=str(default_laps),
            required=True, min_length=1, max_length=5, default=str(default_laps),
        )

        async def on_submit(self, interaction: discord.Interaction) -> None:
            try:
                n = int(self.laps.value)
            except ValueError:
                await interaction.response.send_message("周回数が不正", ephemeral=True)
                return
            if not product_label.startswith("★M"):
                n = 1
            if not 1 <= n <= MAX_LAPS:
                await interaction.response.send_message(
                    f"周回数は 1〜{MAX_LAPS} で指定してください", ephemeral=True)
                return
            await _run_takeover(interaction, self.inheritance_id.value.strip(),
                                self.password.value.strip(), n, use_energy,
                                product_label)
    return LapTakeover


async def _run_takeover(interaction: discord.Interaction,
                        inheritance_id: str, password: str,
                        laps: int, use_energy: bool, product_label: str) -> None:
    from psp_client import PspClient, PspApiError
    from device_profiles import pick as pick_profile
    from account_creator import new_device_unique_id

    await interaction.response.defer(ephemeral=True)

    prof = pick_profile()
    device_id = new_device_unique_id()
    async with PspClient(login_id="", token="", device_unique_id=device_id,
                         d9_val="error:empty uc.", user_agent=prof.user_agent()) as c:
        try:
            await c.get_system_info()
        except PspApiError:
            pass
        async with bot.takeover_lock:
            res = await c.takeover_by_password(inheritance_id, password)

    if not res.get("ok"):
        step = res.get("step", "?")
        await interaction.followup.send(
            f"❌ 引き継ぎ失敗 ({step}):\n" + "\n".join(res.get("errors", []))[:1500],
            ephemeral=True)
        return

    acc = Account(
        discord_user_id=interaction.user.id,
        login_id=res["login_id"], token=res["token"],
        device_unique_id=device_id,
        user_agent=prof.user_agent(), device_name=prof.model,
        note=f"{product_label} ({laps}周 / エナジー{'有' if use_energy else '無'})",
        use_energy=use_energy,
        target_laps=laps,
    )
    bot.store.add(acc)

    prev = res.get("preview") or {}
    raw = res.get("raw") or {}
    user = interaction.user

    team_name = TEAM_NAMES.get(prev.get("team_id"), f"team_id={prev.get('team_id')}")
    status_embed = discord.Embed(title="🔗 引き継ぎ成功 — アカウント情報", color=0x00C851)
    status_embed.add_field(name="プレイヤー名", value=prev.get("user_name", "-"), inline=True)
    status_embed.add_field(name="球団", value=team_name, inline=True)
    status_embed.add_field(name="プレイヤー Lv", value=str(prev.get("level", "-")), inline=True)
    status_embed.add_field(name="登録日", value=prev.get("regist_time", "-"), inline=True)
    status_embed.add_field(name="最終ログイン", value=prev.get("last_access", "-"), inline=True)
    status_embed.add_field(
        name="BAN 状態",
        value=f"あり ⚠ 回数={prev.get('ban_cnt')}" if prev.get("ban") else "なし",
        inline=True)
    status_embed.add_field(
        name="削除リクエスト",
        value="あり ⚠" if raw.get("request_user_delete") else "なし",
        inline=True)
    status_embed.add_field(
        name="引き継ぎ残回数",
        value=str(raw.get("remaining", "-")),
        inline=True)
    status_embed.add_field(name="商品", value=product_label, inline=False)
    status_embed.add_field(
        name="目標周回",
        value=f"{laps} 周 (エナジー{'有' if use_energy else '無'})",
        inline=False)
    try:
        await user.send(embed=status_embed,
                         view=DMControlView(interaction.user.id, res["login_id"]))
    except discord.HTTPException:
        pass

    status = VroadStatus(account=acc, store=bot.store)
    delivered = {"count": 0}

    async def on_event(kind: str, payload: dict[str, Any]) -> None:
        if kind == "lap_done":
            delivered["count"] = int(payload.get("laps_done") or delivered["count"] + 1)
            try:
                await user.send(f"🏆 {delivered['count']}/{laps} 周完了")
            except discord.HTTPException:
                pass
        elif kind == "session_end":
            try:
                await user.send(
                    f"✅ {product_label} 代行完了\n"
                    f"周回 {delivered['count']}/{laps}\n"
                    f"引き継ぎ ID/パスワードはそのまま有効、Bot 側データは削除します。")
            except discord.HTTPException:
                pass
            bot.store.remove(interaction.user.id, acc.login_id)

    status.on_event = on_event
    runner = VroadRunner(status)
    status.task = asyncio.create_task(runner.run(), name=f"takeover-{acc.login_id}")
    bot.set_status(interaction.user.id, acc.login_id, status)

    price = _price_for_laps(laps) if product_label.startswith("★M") else PRICE_PER_RANK
    await interaction.followup.send(
        f"✅ {product_label} 代行開始\n"
        f"login_id = `{res['login_id']}` 周回 {laps} 料金 {price:,} 円\n"
        f"進捗は DM に流します",
        ephemeral=True)


class DMControlView(discord.ui.View):
    """顧客の DM に添付するコントロールボタン (状況/停止)。
    custom_id に login_id を埋めて誰の代行かを識別。"""

    def __init__(self, uid: int, login_id: str):
        super().__init__(timeout=None)
        self.uid = uid
        self.login_id = login_id
        # 動的 custom_id を 2 ボタンに割り当て
        self.children[0].custom_id = f"ctrl_status_{uid}_{login_id}"
        self.children[1].custom_id = f"ctrl_stop_{uid}_{login_id}"

    @discord.ui.button(label="📊 進捗確認", style=discord.ButtonStyle.primary)
    async def status_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("他人の代行は操作できません", ephemeral=True)
            return
        st = bot.get_status(self.uid, self.login_id)
        if not st:
            await interaction.response.send_message("履歴がありません", ephemeral=True)
            return
        s = st.stats
        elapsed = int((s.finished_at or time.time()) - s.started_at)
        state = "▶ 稼働中" if st.running else "■ 停止"
        body = (
            f"{state}  `{self.login_id}`\n"
            f"試合: {s.matches_done}  (勝 {s.matches_won} / 負 {s.matches_lost})\n"
            f"経過: {elapsed}s\n"
            f"スタミナ: {s.last_stamina}  エナジー: {s.last_energy}  Vメダル: {s.last_medal}\n"
            f"停止理由: {s.stopped_reason or '-'}"
        )
        await interaction.response.send_message(body, ephemeral=False)

    @discord.ui.button(label="🛑 代行停止", style=discord.ButtonStyle.danger)
    async def stop_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("他人の代行は停止できません", ephemeral=True)
            return
        st = bot.get_status(self.uid, self.login_id)
        if not st or not st.running:
            await interaction.response.send_message("稼働中の代行はありません", ephemeral=True)
            return
        st.request_stop("customer_dm")
        await interaction.response.send_message(
            f"🛑 停止要求を受け付けました。現在試合終了後に停止します。", ephemeral=False)


class SalesPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label=f"★1〜★8 各1回 日本一 ({PRICE_PER_RANK}円)",
                       style=discord.ButtonStyle.danger, custom_id="buy_rank")
    async def buy_rank(self, interaction: discord.Interaction, _: discord.ui.Button):
        Modal = _build_lap_takeover_modal(1, False, "★1〜★8 各1回")
        await interaction.response.send_modal(Modal())

    @discord.ui.button(label=f"★M 10周 ({PRICE_PER_10_LAPS}円)",
                       style=discord.ButtonStyle.primary, custom_id="buy_m10")
    async def buy_m10(self, interaction: discord.Interaction, _: discord.ui.Button):
        Modal = _build_lap_takeover_modal(10, False, "★M 10周")
        await interaction.response.send_modal(Modal())

    @discord.ui.button(label=f"★M 20周 ({PRICE_PER_10_LAPS*2}円)",
                       style=discord.ButtonStyle.primary, custom_id="buy_m20")
    async def buy_m20(self, interaction: discord.Interaction, _: discord.ui.Button):
        Modal = _build_lap_takeover_modal(20, False, "★M 20周")
        await interaction.response.send_modal(Modal())

    @discord.ui.button(label=f"★M 30周 ({PRICE_PER_10_LAPS*3}円)",
                       style=discord.ButtonStyle.primary, custom_id="buy_m30")
    async def buy_m30(self, interaction: discord.Interaction, _: discord.ui.Button):
        Modal = _build_lap_takeover_modal(30, False, "★M 30周")
        await interaction.response.send_modal(Modal())

    @discord.ui.button(label="★M 周回数カスタム",
                       style=discord.ButtonStyle.success, custom_id="buy_mcustom")
    async def buy_mcustom(self, interaction: discord.Interaction, _: discord.ui.Button):
        Modal = _build_lap_takeover_modal(10, False, "★M カスタム")
        await interaction.response.send_modal(Modal())

    @discord.ui.button(label=f"エナジーあり ★1〜★8 ({PRICE_PER_RANK}円)",
                       style=discord.ButtonStyle.secondary, custom_id="buy_rank_eng")
    async def buy_rank_energy(self, interaction: discord.Interaction, _: discord.ui.Button):
        Modal = _build_lap_takeover_modal(1, True, "★1〜★8 エナジー有")
        await interaction.response.send_modal(Modal())


@bot.tree.command(name="販売パネル",
                  description="販売パネルを設置 (サーバー管理者向け)")
@app_commands.default_permissions(administrator=True)
async def psp_panel(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    embed = discord.Embed(
        title="🏆 プロスピA Vロード 日本一 代行サービス",
        description=(
            "**Vロード (ペナント)** を自動で周回代行します。\n"
            "試合進行・助っ人選択・オーダー調整まで全て自動、"
            "お客様は結果だけ受け取れます。"
        ),
        color=0xFFD700,
    )
    embed.add_field(
        name="💰 料金",
        value=(
            "```\n"
            f"★1〜★8 各1回 日本一    {PRICE_PER_RANK}円\n"
            f"★M 10周              {PRICE_PER_10_LAPS*1:>7,}円\n"
            f"★M 20周              {PRICE_PER_10_LAPS*2:>7,}円\n"
            f"★M 30周              {PRICE_PER_10_LAPS*3:>7,}円\n"
            f"★M 100周             {PRICE_PER_10_LAPS*10:>7,}円\n"
            f"★M 10000周           {PRICE_PER_10_LAPS*1000:>7,}円\n"
            "```"
        ),
        inline=False)
    embed.add_field(
        name="⏱ 速度の目安",
        value=(
            "・1 周 = 約 **2 時間** (日本一 28 勝達成まで)\n"
            "・エナジーあり: 最速 **1 時間/周**\n"
            "・エナジーなし: **2〜7 時間/周**\n"
            "・1 日 80 試合 / 1 セッション 40 試合まで"
        ),
        inline=False)
    embed.add_field(
        name="🎁 エナジー使用について",
        value=(
            "・**使用あり**: 10 周で約 350 エナジー、高速完了\n"
            "・**使用なし**: 時間はかかるが安全・エナジー温存"
        ),
        inline=False)
    embed.add_field(
        name="⚠ 制約事項",
        value=(
            "・**引き継ぎコード + パスワード**が必須 (アプリ内で発行)\n"
            "・**プレイヤー Lv.5 前後** で Vロード解放\n"
            "・**BAN リスクはお客様負担**\n"
            "・途中停止可、完了分の返金なし"
        ),
        inline=False)
    embed.add_field(
        name="📝 ご依頼の流れ",
        value=(
            "1️⃣ 下のボタンから商品を選択\n"
            "2️⃣ 引き継ぎコード (`trans_cd`, 8 文字) + パスワード入力\n"
            "3️⃣ 自動代行開始、試合ごとの進捗は **DM にリアルタイム配信**\n"
            "4️⃣ 完了後 DM で最終通知"
        ),
        inline=False)
    embed.set_footer(text="👇 ご依頼はこちらから 👇")

    await interaction.channel.send(embed=embed, view=SalesPanel())
    await interaction.response.send_message("販売パネルを設置した", ephemeral=True)


# (顧客用スラッシュコマンドは廃止 — DM 内のボタンで操作完結)


@bot.tree.command(name="新規発行",
                  description="(管理者) 新規アカウント作成 → 引き継ぎコード/パスワードを DM")
@app_commands.default_permissions(administrator=True)
async def psp_create(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    from account_creator import create_full_account
    await interaction.response.defer(ephemeral=True)

    async with bot.signup_lock:
        full = await create_full_account()

    if not full.get("ok"):
        errors = full.get("errors", [])
        await interaction.followup.send(
            f"❌ 新規発行失敗\n```\n" + "\n".join(errors)[:1500] + "\n```",
            ephemeral=True)
        return

    embed = discord.Embed(title="🆕 新規アカウント発行完了", color=0x00C851)
    embed.add_field(name="login_id", value=f"`{full['login_id']}`", inline=True)
    embed.add_field(name="プレイヤー名", value=full["user_name"], inline=True)
    embed.add_field(name="端末プロファイル", value=full["device_name"], inline=True)
    embed.add_field(name="🔑 引き継ぎコード (trans_cd)",
                     value=f"```\n{full['trans_cd']}\n```", inline=False)
    embed.add_field(name="🔐 引き継ぎパスワード",
                     value=f"```\n{full['trans_password']}\n```", inline=False)
    embed.set_footer(text="この情報は絶対に他人に教えないでください")
    try:
        await interaction.user.send(embed=embed)
        dm_note = "引き継ぎ情報を DM に送信"
    except discord.HTTPException:
        dm_note = "DM 送信失敗 (DM オフの可能性)"

    await interaction.followup.send(
        f"✅ 新規発行完了\n"
        f"login_id = `{full['login_id']}`\n{dm_note}",
        ephemeral=True)


@tasks.loop(minutes=10)
async def daily_reset_loop() -> None:
    now = time.time()
    for uid, accs in list(bot.store._data.items()):
        touched = False
        for a in accs:
            if now - a.daily_reset_ts > 24 * 3600:
                a.daily_count = 0
                a.daily_reset_ts = now
                touched = True
        if touched:
            bot.store._save()


@bot.event
async def on_ready() -> None:
    log.info("ready as %s", bot.user)
    if not daily_reset_loop.is_running():
        daily_reset_loop.start()


def main() -> None:
    if not TOKEN:
        print("DISCORD_TOKEN を .env に入れてください (.env.example を参考に)")
        return
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
