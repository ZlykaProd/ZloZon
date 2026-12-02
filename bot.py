import os
import re
import asyncio
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from datetime import datetime, timezone, timedelta

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "zlozon.db")

if not TOKEN:
    raise RuntimeError("Не задан DISCORD_TOKEN в файле .env")
if OWNER_ID <= 0:
    raise RuntimeError("Не задан корректный OWNER_ID в файле .env")

PRODUCTS = {
    "pain": {"name": "Убийцы боли", "pack": "5 штук", "price": 42000},
    "patch": {"name": "Биозаплатки", "pack": "3 штуки", "price": 23000},
    "boots": {"name": "ТОПОТЫ", "pack": "4 штуки", "price": 20000},
}

async def load_products():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT name, quantity_label, price FROM products ORDER BY id")
        rows = await cur.fetchall()
    return [{"name": r[0], "pack": r[1], "price": int(r[2])} for r in rows]


intents = discord.Intents.default()
intents.members = True
intents.invites = True
bot = commands.Bot(command_prefix="!", intents=intents)
PURCHASE_COOLDOWN = 180
_invite_cache = {}


def money(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def channel_id_from_link(value: str) -> int | None:
    value = value.strip()
    match = re.search(r"(?:discord(?:app)?\.com/channels/\d+/|^)(\d{15,22})/?$", value)
    return int(match.group(1)) if match else None


async def get_setting(db, key: str):
    cur = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = await cur.fetchone()
    return row[0] if row else None


async def set_setting(db, key: str, value: str):
    await db.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    await db.commit()


async def owner_dm(embed: discord.Embed):
    try:
        owner = await bot.fetch_user(OWNER_ID)
        return await owner.send(embed=embed)
    except discord.HTTPException:
        return None


def is_manager(interaction: discord.Interaction) -> bool:
    return bool(interaction.guild and (
        interaction.user.guild_permissions.manage_guild
        or interaction.user.guild_permissions.administrator
    ))


async def manager_check(interaction: discord.Interaction) -> bool:
    if not is_manager(interaction):
        await interaction.response.send_message(
            "Эта команда доступна только модераторам с правом «Управлять сервером».",
            ephemeral=True,
        )
        return False
    return True



async def get_balance(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT balance FROM cashback WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
    return int(row[0]) if row else 0

async def change_balance(user_id: int, amount: int, reason: str, actor_id: int | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO cashback(user_id,balance) VALUES(?,0)", (user_id,))
        await db.execute("UPDATE cashback SET balance=MAX(0,balance+?) WHERE user_id=?", (amount,user_id))
        await db.execute("INSERT INTO cashback_log(user_id,amount,reason,actor_id,created_at) VALUES(?,?,?,?,?)",
                         (user_id,amount,reason,actor_id,datetime.now(timezone.utc).isoformat()))
        await db.commit()
    return await get_balance(user_id)

async def send_ref_log(guild: discord.Guild, text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        channel_id = await get_setting(db, f"ref_log:{guild.id}")
    if channel_id:
        channel = guild.get_channel(int(channel_id))
        if channel:
            try: await channel.send(text)
            except discord.HTTPException: pass

async def refresh_voice_stats(guild: discord.Guild):
    async with aiosqlite.connect(DB_PATH) as db:
        member_voice = await get_setting(db, f"stat_voice:{guild.id}")
        sales_voice = await get_setting(db, f"statsell_voice:{guild.id}")
        cur = await db.execute("SELECT COUNT(*) FROM member_history WHERE guild_id=?", (guild.id,))
        members = (await cur.fetchone())[0]
        cur = await db.execute("SELECT COUNT(*) FROM orders WHERE guild_id=? AND status='closed'", (guild.id,))
        sales = (await cur.fetchone())[0]
    for cid, name in ((member_voice, f"Участники: {members}"), (sales_voice, f"Сделки: {sales}")):
        if cid:
            ch = guild.get_channel(int(cid))
            if isinstance(ch, discord.VoiceChannel) and ch.name != name:
                try: await ch.edit(name=name, reason="Статистика ZloZon")
                except discord.HTTPException: pass

class ReferralPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
    @discord.ui.button(label="Получить реферальную ссылку", style=discord.ButtonStyle.success, emoji="🔗", custom_id="zlozon:ref_link")
    async def make_link(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild:
            await interaction.response.send_message("Используй кнопку на сервере.", ephemeral=True); return
        try:
            invite = await interaction.channel.create_invite(max_age=0, max_uses=0, unique=True, reason=f"Реферал {interaction.user.id}")
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("INSERT OR REPLACE INTO referral_invites(code,guild_id,inviter_id,created_at) VALUES(?,?,?,?)",
                                 (invite.code,interaction.guild.id,interaction.user.id,datetime.now(timezone.utc).isoformat()))
                await db.commit()
            await interaction.response.send_message(f"Твоя ссылка: {invite.url}\nЗа каждого нового участника, который зайдёт по ней, начислим **100 кешбека**.", ephemeral=True)
        except discord.HTTPException:
            await interaction.response.send_message("Не удалось создать приглашение. Проверь право «Создавать приглашения». ", ephemeral=True)

class CheckBalanceView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Проверить баланс", style=discord.ButtonStyle.primary, emoji="💰", custom_id="zlozon:check_balance")
    async def check_balance(self, interaction: discord.Interaction, button: discord.ui.Button):
        balance = await get_balance(interaction.user.id)
        await interaction.response.send_message(
            f"💰 Баланс {interaction.user.mention}: **{money(balance)} кешбека**",
            ephemeral=True,
        )


class CashbackProductSelect(discord.ui.Select):
    def __init__(self, products):
        options = [discord.SelectOption(label=x[1][:100], description=f"{money(x[2])} кешбека"[:100], value=str(x[0])) for x in products[:25]]
        super().__init__(placeholder="Выбери товар за кешбек…", options=options, custom_id="zlozon:cashback_product_select")
        self.products = products

    async def callback(self, interaction: discord.Interaction):
        item = next(x for x in self.products if x[0] == int(self.values[0]))
        await interaction.response.send_modal(CashbackBuyModal(item))


class CashbackShopView(discord.ui.View):
    def __init__(self, products):
        super().__init__(timeout=None)
        if products:
            self.add_item(CashbackProductSelect(products))


class CashbackBuyModal(discord.ui.Modal):
    def __init__(self, product):
        super().__init__(title="Количество товара за кешбек")
        self.product = product
        self.qty = discord.ui.TextInput(label="Количество", placeholder="1", min_length=1, max_length=2)
        self.add_item(self.qty)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            qty = int(str(self.qty.value))
            if not 1 <= qty <= 99:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Укажи число от 1 до 99.", ephemeral=True)
            return
        total = int(self.product[2]) * qty
        embed = discord.Embed(title="Проверь покупку за кешбек • ZloZon", color=discord.Color.purple())
        embed.add_field(name="Товар", value=self.product[1], inline=True)
        embed.add_field(name="Количество", value=str(qty), inline=True)
        embed.add_field(name="Итого", value=f"**{money(total)} кешбека**", inline=False)
        embed.add_field(name="Твой баланс", value=f"{money(await get_balance(interaction.user.id))} кешбека", inline=False)
        await interaction.response.send_message(embed=embed, view=ConfirmCashbackOrderView(self.product, qty), ephemeral=True)


class ConfirmCashbackOrderView(discord.ui.View):
    def __init__(self, product, quantity):
        super().__init__(timeout=180)
        self.product = product
        self.quantity = quantity

    @discord.ui.button(label="Подтвердить покупку", style=discord.ButtonStyle.success, emoji="🛒")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        total = int(self.product[2]) * self.quantity
        now = datetime.now(timezone.utc)
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute("SELECT last_purchase FROM purchase_cooldowns WHERE user_id=?", (interaction.user.id,))
            last = await cur.fetchone()
            if last:
                elapsed = (now - datetime.fromisoformat(last[0])).total_seconds()
                if elapsed < PURCHASE_COOLDOWN:
                    await interaction.followup.send(f"Подожди {int(PURCHASE_COOLDOWN-elapsed)} сек. перед следующей покупкой.", ephemeral=True)
                    return
            cur = await db.execute("SELECT balance FROM cashback WHERE user_id=?", (interaction.user.id,))
            row = await cur.fetchone()
            balance = int(row[0]) if row else 0
            if balance < total:
                await interaction.followup.send(f"Не хватает кешбека. Баланс: {money(balance)}, нужно: {money(total)}.", ephemeral=True)
                return
            await db.execute("UPDATE cashback SET balance=balance-? WHERE user_id=?", (total, interaction.user.id))
            await db.execute("INSERT INTO purchase_cooldowns(user_id,last_purchase) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET last_purchase=excluded.last_purchase", (interaction.user.id, now.isoformat()))
            cur = await db.execute("INSERT INTO orders(user_id,username,product,quantity,price,created_at,guild_id,status,cashback_cost) VALUES(?,?,?,?,?,?,?,'open',?)", (interaction.user.id, str(interaction.user), self.product[1], self.quantity, str(total), now.isoformat(), interaction.guild_id, total))
            order_id = cur.lastrowid
            order_channel = await get_setting(db, "order_channel")
            await db.commit()
        await interaction.edit_original_response(content=f"✅ Заявка за кешбек №{order_id} отправлена. Списано {money(total)} кешбека.", embed=None, view=None)
        if order_channel:
            channel = bot.get_channel(int(order_channel))
            if channel:
                embed = discord.Embed(title=f"🎟️ Заказ за кешбек №{order_id}", description=f"Покупатель: {interaction.user.mention}\nТовар: **{self.product[1]}** × {self.quantity}\nСписано: **{money(total)} кешбека**", color=discord.Color.purple())
                try:
                    await channel.send(embed=embed, view=CloseOrderView(order_id, interaction.user.id, 0))
                except discord.HTTPException:
                    pass

class CloseOrderView(discord.ui.View):
    def __init__(self, order_id: int, buyer_id: int, cash_price: int):
        super().__init__(timeout=None); self.order_id=order_id; self.buyer_id=buyer_id; self.cash_price=cash_price
    @discord.ui.button(label="Закрыть сделку",style=discord.ButtonStyle.success,emoji="✅")
    async def close(self,interaction:discord.Interaction,button:discord.ui.Button):
        if not is_manager(interaction):
            await interaction.response.send_message("Только модератор может закрыть сделку.",ephemeral=True); return
        async with aiosqlite.connect(DB_PATH) as db:
            cur=await db.execute("SELECT status,user_id,price,guild_id,cashback_cost FROM orders WHERE id=?",(self.order_id,)); row=await cur.fetchone()
            if not row or row[0]=='closed':
                await interaction.response.send_message("Сделка уже закрыта или не найдена.",ephemeral=True); return
            cashback=int(str(row[2]).replace('.','')) if str(row[2]).replace('.','').isdigit() else 0
            cashback_percent = 3
            buyer = interaction.guild.get_member(int(row[1])) if interaction.guild else None
            if buyer:
                role_ids = [role.id for role in buyer.roles]
                if role_ids:
                    placeholders = ",".join("?" for _ in role_ids)
                    rate_cur = await db.execute(
                        f"SELECT MAX(percent) FROM role_cashback WHERE role_id IN ({placeholders})",
                        role_ids,
                    )
                    rate_row = await rate_cur.fetchone()
                    if rate_row and rate_row[0] is not None:
                        cashback_percent = max(0, min(8, int(rate_row[0])))
            reward=(cashback*cashback_percent)//100 if int(row[4] or 0)==0 else 0
            await db.execute("UPDATE orders SET status='closed',closed_at=? WHERE id=?",(datetime.now(timezone.utc).isoformat(),self.order_id))
            await db.commit()
        if reward:
            bal=await change_balance(int(row[1]),reward,f"{cashback_percent}% кешбек за сделку №{self.order_id}",interaction.user.id)
            await send_ref_log(interaction.guild,f"💸 {interaction.user.mention} закрыл сделку №{self.order_id}. Начислено <@{row[1]}> **{money(reward)} кешбека ({cashback_percent}%)**. Баланс: {money(bal)}")
        await refresh_voice_stats(interaction.guild)
        button.disabled=True
        await interaction.response.edit_message(content=f"✅ Сделка №{self.order_id} закрыта."+(f" Начислено {money(reward)} кешбека." if reward else ""),view=self)

class ProductSelect(discord.ui.Select):
    def __init__(self, products):
        options = [
            discord.SelectOption(
                label=p["name"][:100],
                value=str(i),
                description=f'{p["pack"]} • {money(p["price"])}'[:100],
            )
            for i, p in enumerate(products[:25])
        ]
        super().__init__(
            placeholder="Выберите товар…",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.products = products

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(QuantityModal(self.products[int(self.values[0])]))


class ProductSelectView(discord.ui.View):
    def __init__(self, products):
        super().__init__(timeout=180)
        self.add_item(ProductSelect(products))


class QuantityModal(discord.ui.Modal):
    def __init__(self, product: dict):
        super().__init__(title="Количество товара")
        self.product = product
        self.quantity = discord.ui.TextInput(
            label="Сколько наборов/единиц нужно?",
            placeholder="Например: 2",
            min_length=1,
            max_length=2,
            required=True,
        )
        self.promo = discord.ui.TextInput(label="Промокод (необязательно)", placeholder="Можно оставить пустым", required=False, max_length=40)
        self.add_item(self.quantity)
        self.add_item(self.promo)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            qty = int(str(self.quantity.value))
            if not 1 <= qty <= 99:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Укажи целое число от 1 до 99.", ephemeral=True)
            return

        product = self.product
        total = product["price"] * qty
        embed = discord.Embed(
            title="Проверьте заказ • ZloZon",
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Товар", value=product["name"], inline=True)
        embed.add_field(name="Количество", value=str(qty), inline=True)
        embed.add_field(name="Стоимость", value=f"Итого: **{money(total)}**", inline=False)
        embed.set_footer(text="Нажмите «Подтвердить заказ», чтобы отправить заявку.")
        await interaction.response.send_message(
            embed=embed,
            view=ConfirmOrderView(product, qty, str(self.promo.value).strip()),
            ephemeral=True,
        )


class ConfirmOrderView(discord.ui.View):
    def __init__(self, product: dict, quantity: int, promo_code: str = ""):
        super().__init__(timeout=180)
        self.product = product
        self.quantity = quantity
        self.promo_code = promo_code

    @discord.ui.button(label="Подтвердить заказ", style=discord.ButtonStyle.success, emoji="🛒")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        product = self.product
        subtotal = product["price"] * self.quantity
        promo_discount = 0
        promo_name = ""
        if self.promo_code:
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("SELECT discount, expires_at FROM promo_codes WHERE name=? COLLATE NOCASE", (self.promo_code,))
                promo = await cur.fetchone()
            if promo and datetime.fromisoformat(promo[1]) > datetime.now(timezone.utc):
                promo_discount = int(promo[0])
                promo_name = self.promo_code
        total = max(0, subtotal * (100 - promo_discount) // 100)
        price_text = f'{money(product["price"])} за количество ({product["pack"]})'
        total_text = money(total)

        order_id = None
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute("SELECT last_purchase FROM purchase_cooldowns WHERE user_id=?", (interaction.user.id,))
            last = await cur.fetchone()
            now = datetime.now(timezone.utc)
            if last:
                elapsed = (now - datetime.fromisoformat(last[0])).total_seconds()
                if elapsed < PURCHASE_COOLDOWN:
                    await interaction.followup.send(f"Подожди {int(PURCHASE_COOLDOWN-elapsed)} сек. перед следующей покупкой.", ephemeral=True)
                    return
            await db.execute("INSERT INTO purchase_cooldowns(user_id,last_purchase) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET last_purchase=excluded.last_purchase", (interaction.user.id, now.isoformat()))
            cur = await db.execute(
                """INSERT INTO orders(user_id, username, product, quantity, price, created_at, guild_id, status, cashback_cost)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'open', 0)""",
                (
                    interaction.user.id,
                    str(interaction.user),
                    product["name"],
                    self.quantity,
                    total_text,
                    now.isoformat(),
                    interaction.guild_id,
                ),
            )
            order_id = cur.lastrowid
            if promo_name:
                await db.execute("INSERT INTO order_promos(order_id,code,discount) VALUES(?,?,?)", (order_id, promo_name, promo_discount))
            await db.commit()
            order_channel = await get_setting(db, "order_channel")

        embed = discord.Embed(
            title=f"🛒 Новая заявка ZloZon №{order_id}",
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Покупатель", value=f"{interaction.user.mention}\n`{interaction.user.id}`", inline=False)
        embed.add_field(name="Товар", value=product["name"], inline=True)
        embed.add_field(name="Количество", value=str(self.quantity), inline=True)
        embed.add_field(name="Цена", value=price_text, inline=False)
        if promo_discount:
            embed.add_field(name="Промокод", value=f"{promo_name} (-{promo_discount}%)", inline=True)
            embed.add_field(name="До скидки", value=money(subtotal), inline=True)
        embed.add_field(name="Итого", value=total_text, inline=False)

        sent_to_channel = False
        if order_channel:
            channel = bot.get_channel(int(order_channel))
            if channel is None:
                try:
                    channel = await bot.fetch_channel(int(order_channel))
                except discord.HTTPException:
                    channel = None
            if channel and hasattr(channel, "send"):
                try:
                    await channel.send(embed=embed, view=CloseOrderView(order_id, interaction.user.id, total))
                    sent_to_channel = True
                except discord.HTTPException:
                    pass

        dm_message = await owner_dm(embed)
        await interaction.edit_original_response(
            content=(
                "✅ Заявка отправлена! Администратор получит её в личные сообщения"
                + (" и в канал заявок." if sent_to_channel else ".")
            ),
            embed=None,
            view=None,
        )


class ReviewStarsSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label=f"{n} из 5", value=str(n), emoji="⭐")
            for n in range(1, 6)
        ]
        super().__init__(placeholder="Сколько звёзд поставите?", options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ReviewModal(int(self.values[0])))


class ReviewStartView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(ReviewStarsSelect())


class ReviewModal(discord.ui.Modal):
    def __init__(self, stars: int):
        super().__init__(title="Отзыв о ZloZon")
        self.stars = stars
        self.product = discord.ui.TextInput(
            label="Что покупали?",
            placeholder="Название товара",
            max_length=100,
            required=True,
        )
        self.comment = discord.ui.TextInput(
            label="Комментарий",
            placeholder="Поделитесь впечатлениями…",
            style=discord.TextStyle.paragraph,
            min_length=3,
            max_length=1000,
            required=True,
        )
        self.add_item(self.product)
        self.add_item(self.comment)

    async def on_submit(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT user_id FROM review_claims WHERE user_id = ?", (interaction.user.id,)
            )
            if await cur.fetchone():
                await interaction.response.send_message(
                    "Ты уже оставлял отзыв. Повторно отправить отзыв нельзя.",
                    ephemeral=True,
                )
                return

            cur = await db.execute(
                """INSERT INTO reviews(user_id, username, stars, product, comment, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    interaction.user.id,
                    str(interaction.user),
                    self.stars,
                    str(self.product.value).strip(),
                    str(self.comment.value).strip(),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            review_id = cur.lastrowid
            await db.execute(
                "INSERT OR IGNORE INTO review_claims(user_id, claimed_at) VALUES (?, ?)",
                (interaction.user.id, datetime.now(timezone.utc).isoformat()),
            )
            await db.commit()

        embed = discord.Embed(
            title=f"⭐ Новый отзыв ZloZon №{review_id}",
            color=discord.Color.gold(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Покупатель", value=f"{interaction.user} (`{interaction.user.id}`)", inline=False)
        embed.add_field(name="Оценка", value="⭐" * self.stars + f" ({self.stars}/5)", inline=True)
        embed.add_field(name="Что купили", value=str(self.product.value), inline=False)
        embed.add_field(name="Комментарий", value=str(self.comment.value), inline=False)

        async with aiosqlite.connect(DB_PATH) as db:
            forum_id = await get_setting(db, f"review_forum:{interaction.guild_id}")
        if forum_id:
            forum = interaction.guild.get_channel(int(forum_id)) if interaction.guild else None
            if isinstance(forum, discord.ForumChannel):
                try:
                    await forum.create_thread(name=f"{str(interaction.user)[:70]} • {'⭐'*self.stars}", content=f"Отзыв №{review_id}", embeds=[embed])
                except discord.HTTPException as exc:
                    print(f"Не удалось опубликовать отзыв на форум: {exc}")
        dm_message = await owner_dm(embed)
        if dm_message:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE reviews SET dm_channel_id=?, dm_message_id=? WHERE id=?",
                    (dm_message.channel.id, dm_message.id, review_id),
                )
                await db.commit()

        await interaction.response.send_message(
            f"Спасибо! Твой отзыв отправлен. Номер отзыва: **{review_id}**.",
            ephemeral=True,
        )


class ReviewPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Оставить отзыв",
        style=discord.ButtonStyle.primary,
        emoji="⭐",
        custom_id="zlozon:leave_review",
    )
    async def review(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT user_id FROM review_claims WHERE user_id=?", (interaction.user.id,)
            )
            if await cur.fetchone():
                await interaction.response.send_message(
                    "Ты уже оставлял отзыв. Можно оставить только один отзыв на аккаунт.",
                    ephemeral=True,
                )
                return
        await interaction.response.send_message(
            "Выбери оценку, затем укажи купленный товар и комментарий.",
            view=ReviewStartView(),
            ephemeral=True,
        )


class BuyPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Посмотреть товары",
        style=discord.ButtonStyle.success,
        emoji="🛍️",
        custom_id="zlozon:open_shop",
    )
    async def buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        products = await load_products()
        if not products:
            await interaction.response.send_message("Каталог пока пуст.", ephemeral=True)
            return
        embed = discord.Embed(
            title="Каталог ZloZon",
            description="Выбери товар из списка. После этого укажи количество.",
            color=discord.Color.blurple(),
        )
        for product in products[:25]:
            embed.add_field(
                name=product["name"],
                value=f'{product["pack"]} • {money(product["price"])}',
                inline=False,
            )
        await interaction.response.send_message(
            embed=embed,
            view=ProductSelectView(products),
            ephemeral=True,
        )



@bot.event
async def on_invite_create(invite: discord.Invite):
    if invite.guild:
        try:
            invites = await invite.guild.invites()
            _invite_cache[invite.guild.id] = {i.code: (i.uses or 0) for i in invites}
        except discord.HTTPException:
            pass


@bot.event
async def on_invite_delete(invite: discord.Invite):
    if invite.guild:
        try:
            invites = await invite.guild.invites()
            _invite_cache[invite.guild.id] = {i.code: (i.uses or 0) for i in invites}
        except discord.HTTPException:
            pass


@bot.event
async def on_member_join(member: discord.Member):
    async with aiosqlite.connect(DB_PATH) as db:
        role_id = await get_setting(db, f"autorole:{member.guild.id}")
        hi_id = await get_setting(db, f"hi_channel:{member.guild.id}")
        await db.execute("INSERT OR IGNORE INTO member_history(guild_id,user_id,joined_at) VALUES(?,?,?)",(member.guild.id,member.id,datetime.now(timezone.utc).isoformat()))
        await db.commit()
    if role_id:
        role = member.guild.get_role(int(role_id))
        if role:
            try: await member.add_roles(role, reason="Автоматическая роль ZloZon")
            except discord.HTTPException: pass
    inviter_id=None; used_code=None
    try:
        current=await member.guild.invites(); old=_invite_cache.get(member.guild.id,{})
        for inv in current:
            if inv.uses and inv.uses > old.get(inv.code,0): used_code=inv.code; break
        _invite_cache[member.guild.id]={i.code:i.uses or 0 for i in current}
        if used_code:
            async with aiosqlite.connect(DB_PATH) as db:
                cur=await db.execute("SELECT inviter_id FROM referral_invites WHERE code=?",(used_code,)); row=await cur.fetchone()
                if row: inviter_id=int(row[0])
    except discord.HTTPException as exc:
        print(f"Не удалось определить использованное приглашение на {member.guild.id}: {exc}. Проверь право Manage Server / Manage Guild у бота.")
    if inviter_id and inviter_id != member.id:
        async with aiosqlite.connect(DB_PATH) as db:
            cur=await db.execute("SELECT 1 FROM referral_rewards WHERE invited_id=?",(member.id,)); exists=await cur.fetchone()
            if not exists:
                await db.execute("INSERT INTO referral_rewards(inviter_id,invited_id,guild_id,created_at) VALUES(?,?,?,?)",(inviter_id,member.id,member.guild.id,datetime.now(timezone.utc).isoformat()))
                await db.commit(); balance=await change_balance(inviter_id,5000,f"Реферал {member.id}")
                await send_ref_log(member.guild,f"🔗 Новый реферал: <@{inviter_id}> пригласил {member.mention}. Начислено **5 000 кешбека**. Баланс: {money(balance)}")
    if hi_id:
        ch=member.guild.get_channel(int(hi_id))
        if ch:
            ref=f"Приглашение: `{used_code or 'не определено'}`\nПригласил: {f'<@{inviter_id}>' if inviter_id else 'не определён'}"
            await ch.send(f"👋 Добро пожаловать, {member.mention}!\nДата: <t:{int(datetime.now(timezone.utc).timestamp())}:F>\n{ref}")
    await refresh_voice_stats(member.guild)

@bot.event
async def on_member_remove(member: discord.Member):
    async with aiosqlite.connect(DB_PATH) as db:
        bye_id=await get_setting(db,f"bb_channel:{member.guild.id}")
    if bye_id:
        ch=member.guild.get_channel(int(bye_id))
        if ch:
            await ch.send(f"🚪 **{member}** покинул сервер.\nДата: <t:{int(datetime.now(timezone.utc).timestamp())}:F>")


@bot.event
async def on_ready():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS products(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                quantity_label TEXT NOT NULL,
                price INTEGER NOT NULL CHECK(price > 0)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS review_claims(
                user_id INTEGER PRIMARY KEY,
                claimed_at TEXT NOT NULL
            )
        """)
        cur = await db.execute("SELECT COUNT(*) FROM products")
        if (await cur.fetchone())[0] == 0:
            await db.executemany(
                "INSERT INTO products(name, quantity_label, price) VALUES (?, ?, ?)",
                [
                    ("Убийцы боли", "5 штук", 42000),
                    ("Биозаплатки", "3 штуки", 23000),
                    ("ТОПОТЫ", "4 штуки", 20000),
                ],
            )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                product TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                price TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reviews(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL UNIQUE,
                username TEXT NOT NULL,
                stars INTEGER NOT NULL,
                product TEXT NOT NULL,
                comment TEXT NOT NULL,
                created_at TEXT NOT NULL,
                dm_channel_id INTEGER,
                dm_message_id INTEGER
            )
        """)
        await db.execute(
            "INSERT OR IGNORE INTO review_claims(user_id, claimed_at) "
            "SELECT user_id, created_at FROM reviews"
        )
        await db.execute("CREATE TABLE IF NOT EXISTS cashback(user_id INTEGER PRIMARY KEY,balance INTEGER NOT NULL DEFAULT 0)")
        await db.execute("CREATE TABLE IF NOT EXISTS cashback_log(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,amount INTEGER,reason TEXT,actor_id INTEGER,created_at TEXT)")
        await db.execute("CREATE TABLE IF NOT EXISTS cashback_products(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT UNIQUE,price INTEGER NOT NULL)")
        await db.execute("CREATE TABLE IF NOT EXISTS role_cashback(role_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, percent INTEGER NOT NULL CHECK(percent BETWEEN 0 AND 8))")
        await db.execute("CREATE TABLE IF NOT EXISTS referral_invites(code TEXT PRIMARY KEY,guild_id INTEGER,inviter_id INTEGER,created_at TEXT)")
        await db.execute("CREATE TABLE IF NOT EXISTS referral_rewards(inviter_id INTEGER,invited_id INTEGER UNIQUE,guild_id INTEGER,created_at TEXT)")
        await db.execute("CREATE TABLE IF NOT EXISTS member_history(guild_id INTEGER,user_id INTEGER,joined_at TEXT,PRIMARY KEY(guild_id,user_id))")
        await db.execute("CREATE TABLE IF NOT EXISTS purchase_cooldowns(user_id INTEGER PRIMARY KEY,last_purchase TEXT)")
        await db.execute("CREATE TABLE IF NOT EXISTS promo_codes(name TEXT PRIMARY KEY COLLATE NOCASE,discount INTEGER NOT NULL,expires_at TEXT NOT NULL,created_by INTEGER,created_at TEXT NOT NULL)")
        await db.execute("CREATE TABLE IF NOT EXISTS order_promos(order_id INTEGER PRIMARY KEY,code TEXT,discount INTEGER)")
        for col, definition in (("guild_id","INTEGER"),("status","TEXT DEFAULT 'open'"),("cashback_cost","INTEGER DEFAULT 0"),("closed_at","TEXT")):
            try: await db.execute(f"ALTER TABLE orders ADD COLUMN {col} {definition}")
            except aiosqlite.OperationalError: pass
        await db.commit()

    if not getattr(bot, "_views_registered", False):
        bot.add_view(BuyPanelView())
        bot.add_view(ReviewPanelView())
        bot.add_view(ReferralPanel())
        bot.add_view(CheckBalanceView())
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute("SELECT id,name,price FROM cashback_products ORDER BY id")
            cashback_products = await cur.fetchall()
        if cashback_products:
            bot.add_view(CashbackShopView(cashback_products))
        bot._views_registered = True

    # Синхронизируем команды непосредственно с каждым сервером:
    # guild-команды появляются практически сразу, в отличие от глобальных.
    for guild in bot.guilds:
        try:
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            print(f"Синхронизировано команд для сервера {guild.name} ({guild.id}): {len(synced)}")
        except Exception as exc:
            print(f"Ошибка синхронизации команд сервера {guild.id}: {type(exc).__name__}: {exc}")

    # Дополнительно публикуем глобальную версию для других серверов.
    try:
        synced_global = await bot.tree.sync()
        print(f"Глобально синхронизировано команд: {len(synced_global)}")
    except Exception as exc:
        print(f"Ошибка глобальной синхронизации команд: {type(exc).__name__}: {exc}")

    for guild in bot.guilds:
        try:
            invites = await guild.invites()
            _invite_cache[guild.id] = {i.code: (i.uses or 0) for i in invites}
        except discord.HTTPException:
            _invite_cache[guild.id] = {}
        async with aiosqlite.connect(DB_PATH) as db:
            await db.executemany(
                "INSERT OR IGNORE INTO member_history(guild_id,user_id,joined_at) VALUES(?,?,?)",
                [(guild.id, m.id, datetime.now(timezone.utc).isoformat()) for m in guild.members]
            )
            await db.commit()
        await refresh_voice_stats(guild)
    print(f"ZloZon запущен как {bot.user} (ID: {bot.user.id})")


@bot.tree.command(name="sell", description="Опубликовать панель покупки ZloZon")
@app_commands.describe(channel_link="Ссылка на канал, где опубликовать каталог")
async def sell(interaction: discord.Interaction, channel_link: str):
    if not await manager_check(interaction):
        return
    channel_id = channel_id_from_link(channel_link)
    if not channel_id:
        await interaction.response.send_message(
            "Не смог распознать ссылку. Вставь ссылку вида https://discord.com/channels/ID_СЕРВЕРА/ID_КАНАЛА",
            ephemeral=True,
        )
        return
    try:
        channel = await bot.fetch_channel(channel_id)
        embed = discord.Embed(
            title="🛍️ Магазин ZloZon",
            description=(
                "Добро пожаловать в **ZloZon**!\n\n"
                "Чтобы посмотреть товары и оформить заказ, нажми кнопку **«Посмотреть товары»** ниже.\n"
                "Каталог и оформление заказа будут видны только тебе."
            ),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="ZloZon • Магазин игровых товаров")
        await channel.send(embed=embed, view=BuyPanelView())
        await interaction.response.send_message(f"Панель покупки опубликована в {channel.mention}.", ephemeral=True)
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        await interaction.response.send_message(
            "Не удалось отправить сообщение. Проверь ссылку и права бота на просмотр канала и отправку сообщений.",
            ephemeral=True,
        )


@bot.tree.command(name="otz", description="Опубликовать панель отзывов ZloZon")
@app_commands.describe(channel_link="Ссылка на канал, где опубликовать кнопку отзывов")
async def otz(interaction: discord.Interaction, channel_link: str):
    if not await manager_check(interaction):
        return
    channel_id = channel_id_from_link(channel_link)
    if not channel_id:
        await interaction.response.send_message(
            "Вставь ссылку вида https://discord.com/channels/ID_СЕРВЕРА/ID_КАНАЛА",
            ephemeral=True,
        )
        return
    try:
        channel = await bot.fetch_channel(channel_id)
        embed = discord.Embed(
            title="⭐ Отзывы ZloZon",
            description=(
                "Покупал что-то в **ZloZon**? Будем рады твоему отзыву!\n\n"
                "Нажми кнопку ниже, выбери оценку, укажи купленный товар и оставь комментарий.\n"
                "**Один аккаунт может отправить только один отзыв.**"
            ),
            color=discord.Color.gold(),
        )
        await channel.send(embed=embed, view=ReviewPanelView())
        await interaction.response.send_message(f"Панель отзывов опубликована в {channel.mention}.", ephemeral=True)
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        await interaction.response.send_message(
            "Не удалось отправить сообщение. Проверь ссылку и права бота.",
            ephemeral=True,
        )


@bot.tree.command(name="zayvka", description="Установить канал для заявок на покупку")
@app_commands.describe(channel_link="Ссылка на канал для заявок")
async def zayvka(interaction: discord.Interaction, channel_link: str):
    if not await manager_check(interaction):
        return
    channel_id = channel_id_from_link(channel_link)
    if not channel_id:
        await interaction.response.send_message(
            "Вставь ссылку вида https://discord.com/channels/ID_СЕРВЕРА/ID_КАНАЛА",
            ephemeral=True,
        )
        return
    try:
        channel = await bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise ValueError
        async with aiosqlite.connect(DB_PATH) as db:
            await set_setting(db, "order_channel", str(channel.id))
        await interaction.response.send_message(
            f"Канал заявок установлен: {channel.mention}.", ephemeral=True
        )
    except (discord.Forbidden, discord.NotFound, discord.HTTPException, ValueError):
        await interaction.response.send_message(
            "Не удалось установить канал. Проверь ссылку и доступ бота к нему.",
            ephemeral=True,
        )


@bot.tree.command(name="delcomment", description="Удалить только текст комментария отзыва")
@app_commands.describe(review_id="Номер отзыва")
async def delcomment(interaction: discord.Interaction, review_id: app_commands.Range[int, 1]):
    if not await manager_check(interaction):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT dm_channel_id, dm_message_id FROM reviews WHERE id=?", (review_id,)
        )
        row = await cur.fetchone()
        if not row:
            await interaction.response.send_message("Отзыв с таким номером не найден.", ephemeral=True)
            return
        await db.execute("UPDATE reviews SET comment='[Комментарий удалён модератором]' WHERE id=?", (review_id,))
        await db.commit()

    if row[0] and row[1]:
        try:
            channel = await bot.fetch_channel(row[0])
            message = await channel.fetch_message(row[1])
            embed = message.embeds[0] if message.embeds else discord.Embed(title=f"Отзыв №{review_id}")
            for field in embed.fields:
                if field.name == "Комментарий":
                    field.value = "[Комментарий удалён модератором]"
            await message.edit(embed=embed)
        except discord.HTTPException:
            pass

    await interaction.response.send_message(
        f"Комментарий в отзыве №{review_id} удалён. Сам отзыв и оценка сохранены.",
        ephemeral=True,
    )


@bot.tree.command(name="delotz", description="Полностью удалить отзыв")
@app_commands.describe(review_id="Номер отзыва")
async def delotz(interaction: discord.Interaction, review_id: app_commands.Range[int, 1]):
    if not await manager_check(interaction):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT dm_channel_id, dm_message_id FROM reviews WHERE id=?", (review_id,)
        )
        row = await cur.fetchone()
        if not row:
            await interaction.response.send_message("Отзыв с таким номером не найден.", ephemeral=True)
            return
        await db.execute("DELETE FROM reviews WHERE id=?", (review_id,))
        await db.commit()

    if row[0] and row[1]:
        try:
            channel = await bot.fetch_channel(row[0])
            message = await channel.fetch_message(row[1])
            await message.delete()
        except discord.HTTPException:
            pass

    await interaction.response.send_message(
        f"Отзыв №{review_id} полностью удалён из базы бота.",
        ephemeral=True,
    )



@bot.tree.command(name="add", description="Добавить товар в каталог ZloZon")
@app_commands.describe(name="Название товара", quantity="Количество в одном наборе/единице", price="Цена за указанное количество")
async def add_product(
    interaction: discord.Interaction,
    name: str,
    quantity: str,
    price: app_commands.Range[int, 1, 2_000_000_000],
):
    if not await manager_check(interaction):
        return
    clean_name, clean_quantity = name.strip(), quantity.strip()
    if not clean_name or not clean_quantity:
        await interaction.response.send_message("Название и количество не должны быть пустыми.", ephemeral=True)
        return
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO products(name, quantity_label, price) VALUES (?, ?, ?)",
                (clean_name, clean_quantity, int(price)),
            )
            await db.commit()
    except aiosqlite.IntegrityError:
        await interaction.response.send_message("Товар с таким названием уже есть. Сначала удали его через `/del`.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"✅ Добавлен товар **{clean_name}** — **{clean_quantity}** за **{money(int(price))}**.",
        ephemeral=True,
    )


@bot.tree.command(name="del", description="Удалить товар из каталога ZloZon")
@app_commands.describe(name="Точное название товара")
async def delete_product(interaction: discord.Interaction, name: str):
    if not await manager_check(interaction):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM products WHERE name = ? COLLATE NOCASE", (name.strip(),))
        await db.commit()
        deleted = cur.rowcount
    if deleted:
        await interaction.response.send_message(f"🗑️ Товар **{name.strip()}** удалён.", ephemeral=True)
    else:
        await interaction.response.send_message("Товар с таким названием не найден.", ephemeral=True)


@bot.tree.command(name="addrules", description="Настроить автороль для новых участников")
@app_commands.describe(role="Роль, которую бот будет выдавать новым участникам")
async def addrules(interaction: discord.Interaction, role: discord.Role):
    if not await manager_check(interaction):
        return
    if role.is_default() or role.managed:
        await interaction.response.send_message("Эту роль нельзя назначить как автороль.", ephemeral=True)
        return
    bot_member = interaction.guild.me
    if bot_member is None or role >= bot_member.top_role:
        await interaction.response.send_message("Подними роль бота выше выбранной роли в настройках сервера.", ephemeral=True)
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await set_setting(db, f"autorole:{interaction.guild.id}", str(role.id))
    await interaction.response.send_message(
        f"✅ Автороль установлена: {role.mention}. Её будут получать новые участники.",
        ephemeral=True,
    )


@bot.tree.command(name="helpzl", description="Показать список команд ZloZon")
async def helpzl(interaction: discord.Interaction):
    embed = discord.Embed(title="📘 Команды ZloZon", description="Справка по командам бота.", color=discord.Color.blurple())
    embed.add_field(name="Магазин и отзывы", value="`/sell channel_link` — опубликовать магазин\n`/otz channel_link` — опубликовать панель отзывов", inline=False)
    embed.add_field(name="Товары", value="`/add name quantity price` — добавить товар\n`/del name` — удалить товар", inline=False)
    embed.add_field(name="Заявки и отзывы", value="`/zayvka channel_link` — выбрать канал заявок\n`/delcomment review_id` — удалить комментарий\n`/delotz review_id` — удалить отзыв целиком", inline=False)
    embed.add_field(name="Настройки", value="`/addrules role` — выдать роль новым участникам\n`/helpzl` — эта справка", inline=False)
    embed.add_field(name="Кешбек и рефералы", value="`/ref` — реферальная панель\n`/shopkes` — магазин кешбека\n`/addkes` — добавить товар\n`/givekes` — выдать кешбек\n`/delkes` — удалить товар из кешбек-магазина\n`/unkes` — списать кешбек\n`/bal` — мой баланс\n`/checkbal channel_link` — панель проверки баланса\n`/pods role percent` — кешбек роли (до 8%)\n`/addpromo` и `/delpromo` — промокоды\n`/statrefadm` — канал логов", inline=False)
    embed.add_field(name="Сервер и статистика", value="`/hi` — приветствия\n`/bb` — прощания\n`/stat` — статистика участников\n`/statsell` — закрытые сделки\n`/reviewforum` — форум отзывов", inline=False)
    embed.set_footer(text="Настройки доступны модераторам с правом «Управлять сервером».")
    await interaction.response.send_message(embed=embed, ephemeral=True)


async def resolve_channel(interaction, link, expected=None):
    cid=channel_id_from_link(link)
    if not cid: return None
    try: ch=await bot.fetch_channel(cid)
    except discord.HTTPException: return None
    if expected and not isinstance(ch,expected): return None
    return ch

@bot.tree.command(name="ref",description="Опубликовать панель реферальной программы")
async def ref_cmd(interaction:discord.Interaction, channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.TextChannel)
    if not ch: await interaction.response.send_message("Не удалось найти текстовый канал по ссылке.",ephemeral=True); return
    await ch.send(embed=discord.Embed(title="🔗 Реферальная программа ZloZon",description="Приглашай новых участников по своей ссылке и получай **5 000 кешбека** за каждого нового приглашённого!",color=discord.Color.purple()),view=ReferralPanel())
    await interaction.response.send_message(f"Реферальная панель опубликована в {ch.mention}.",ephemeral=True)

@bot.tree.command(name="shopkes",description="Опубликовать магазин за кешбек")
async def shopkes(interaction:discord.Interaction,channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.TextChannel)
    if not ch: await interaction.response.send_message("Не удалось найти текстовый канал.",ephemeral=True); return
    async with aiosqlite.connect(DB_PATH) as db:
        cur=await db.execute("SELECT id,name,price FROM cashback_products ORDER BY id"); products=await cur.fetchall()
    await ch.send(embed=discord.Embed(title="💰 Магазин кешбека",description="Выбирай товар, указывай количество и подтверждай покупку. Баланс можно посмотреть командой /bal.",color=discord.Color.gold()),view=CashbackShopView(products))
    await interaction.response.send_message(f"Магазин кешбека опубликован в {ch.mention}.",ephemeral=True)

@bot.tree.command(name="addkes",description="Добавить товар в магазин кешбека")
async def addkes(interaction:discord.Interaction,name:str,price:app_commands.Range[int,1,2000000000]):
    if not await manager_check(interaction): return
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("INSERT INTO cashback_products(name,price) VALUES(?,?)",(name.strip(),price)); await db.commit()
    except aiosqlite.IntegrityError:
        await interaction.response.send_message("Такой товар уже есть.",ephemeral=True); return
    await interaction.response.send_message(f"Добавлен товар **{name}** за **{money(price)} кешбека**.",ephemeral=True)

@bot.tree.command(name="givekes",description="Выдать кешбек участнику")
async def givekes(interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,1,2000000000]):
    if not await manager_check(interaction): return
    bal=await change_balance(member.id,amount,"Ручное начисление",interaction.user.id)
    await interaction.response.send_message(f"Выдано {money(amount)}. Баланс {member.mention}: {money(bal)}.",ephemeral=True)

@bot.tree.command(name="delkes",description="Удалить товар из магазина кешбека")
async def delkes(interaction:discord.Interaction,name:str):
    if not await manager_check(interaction): return
    async with aiosqlite.connect(DB_PATH) as db:
        cur=await db.execute("DELETE FROM cashback_products WHERE name=? COLLATE NOCASE",(name.strip(),))
        await db.commit()
    await interaction.response.send_message("Товар удалён." if cur.rowcount else "Товар не найден.",ephemeral=True)

@bot.tree.command(name="unkes",description="Списать кешбек у участника")
async def unkes(interaction:discord.Interaction,member:discord.Member,amount:app_commands.Range[int,1,2000000000]):
    if not await manager_check(interaction): return
    old=await get_balance(member.id); bal=await change_balance(member.id,-amount,"Списание кешбека модератором",interaction.user.id)
    await interaction.response.send_message(f"Списано {money(min(old,amount))}. Баланс {member.mention}: {money(bal)}.",ephemeral=True)

@bot.tree.command(name="statrefadm",description="Выбрать канал логов реферального кешбека")
async def statrefadm(interaction:discord.Interaction,channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.TextChannel)
    if not ch: await interaction.response.send_message("Не удалось найти текстовый канал.",ephemeral=True); return
    async with aiosqlite.connect(DB_PATH) as db: await set_setting(db,f"ref_log:{interaction.guild_id}",str(ch.id))
    await interaction.response.send_message(f"Канал логов кешбека: {ch.mention}.",ephemeral=True)

@bot.tree.command(name="hi",description="Выбрать канал приветствий")
async def hi_cmd(interaction:discord.Interaction,channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.TextChannel)
    if not ch: await interaction.response.send_message("Не удалось найти текстовый канал.",ephemeral=True); return
    async with aiosqlite.connect(DB_PATH) as db: await set_setting(db,f"hi_channel:{interaction.guild_id}",str(ch.id))
    await interaction.response.send_message(f"Канал приветствий: {ch.mention}.",ephemeral=True)

@bot.tree.command(name="bb",description="Выбрать канал прощаний")
async def bb_cmd(interaction:discord.Interaction,channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.TextChannel)
    if not ch: await interaction.response.send_message("Не удалось найти текстовый канал.",ephemeral=True); return
    async with aiosqlite.connect(DB_PATH) as db: await set_setting(db,f"bb_channel:{interaction.guild_id}",str(ch.id))
    await interaction.response.send_message(f"Канал прощаний: {ch.mention}.",ephemeral=True)

@bot.tree.command(name="stat",description="Выбрать голосовой канал статистики участников")
async def stat_cmd(interaction:discord.Interaction,channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.VoiceChannel)
    if not ch: await interaction.response.send_message("Укажи ссылку на голосовой канал.",ephemeral=True); return
    async with aiosqlite.connect(DB_PATH) as db: await set_setting(db,f"stat_voice:{interaction.guild_id}",str(ch.id))
    await refresh_voice_stats(interaction.guild); await interaction.response.send_message("Статистика участников настроена.",ephemeral=True)

@bot.tree.command(name="statsell",description="Выбрать голосовой канал статистики закрытых сделок")
async def statsell_cmd(interaction:discord.Interaction,channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.VoiceChannel)
    if not ch: await interaction.response.send_message("Укажи ссылку на голосовой канал.",ephemeral=True); return
    async with aiosqlite.connect(DB_PATH) as db: await set_setting(db,f"statsell_voice:{interaction.guild_id}",str(ch.id))
    await refresh_voice_stats(interaction.guild); await interaction.response.send_message("Статистика сделок настроена.",ephemeral=True)

@bot.tree.command(name="reviewforum",description="Выбрать форум для публикации отзывов")
async def reviewforum(interaction:discord.Interaction,channel_link:str):
    if not await manager_check(interaction): return
    ch=await resolve_channel(interaction,channel_link,discord.ForumChannel)
    if not ch: await interaction.response.send_message("Укажи ссылку на форум-канал Discord.",ephemeral=True); return
    async with aiosqlite.connect(DB_PATH) as db: await set_setting(db,f"review_forum:{interaction.guild_id}",str(ch.id))
    await interaction.response.send_message(f"Отзывы будут публиковаться на форуме {ch.mention}.",ephemeral=True)

@bot.tree.command(name="checkbal", description="Опубликовать кнопку проверки баланса в чате")
@app_commands.describe(channel_link="Ссылка на текстовый канал")
async def checkbal(interaction: discord.Interaction, channel_link: str):
    if not await manager_check(interaction): return
    ch = await resolve_channel(interaction, channel_link, discord.TextChannel)
    if not ch:
        await interaction.response.send_message("Не удалось найти текстовый канал по ссылке.", ephemeral=True)
        return
    embed = discord.Embed(
        title="💰 Баланс кешбека ZloZon",
        description="Нажми кнопку ниже, чтобы приватно посмотреть свой текущий баланс кешбека.",
        color=discord.Color.purple(),
    )
    await ch.send(embed=embed, view=CheckBalanceView())
    await interaction.response.send_message(f"Панель проверки баланса опубликована в {ch.mention}.", ephemeral=True)


@bot.tree.command(name="pods", description="Установить процент кешбека для роли подписки (до 8%)")
@app_commands.describe(role="Роль подписки", percent="Процент кешбека за закрытую сделку: от 1 до 8")
async def pods(interaction: discord.Interaction, role: discord.Role, percent: app_commands.Range[int, 1, 8]):
    if not await manager_check(interaction): return
    if role.is_default() or role.managed:
        await interaction.response.send_message("Выбери обычную роль сервера, не @everyone и не интеграционную роль.", ephemeral=True)
        return
    if interaction.guild and role >= interaction.guild.me.top_role:
        await interaction.response.send_message("Подними роль бота выше этой роли в настройках ролей сервера.", ephemeral=True)
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO role_cashback(role_id,guild_id,percent) VALUES(?,?,?) "
            "ON CONFLICT(role_id) DO UPDATE SET guild_id=excluded.guild_id,percent=excluded.percent",
            (role.id, interaction.guild_id, percent),
        )
        await db.commit()
    await interaction.response.send_message(
        f"Роль {role.mention} настроена: **{percent}% кешбека** за обычные покупки после закрытия сделки. "
        "Если у участника несколько настроенных ролей, применяется наибольший процент.",
        ephemeral=True,
    )


@bot.tree.command(name="bal",description="Посмотреть свой баланс кешбека")
async def bal(interaction:discord.Interaction):
    await interaction.response.send_message(f"💰 Твой баланс: **{money(await get_balance(interaction.user.id))} кешбека**",ephemeral=True)


@bot.tree.command(name="addpromo", description="Создать промокод со скидкой")
@app_commands.describe(name="Название промокода", duration="Срок действия: например 2d или 30m", discount="Скидка в процентах")
async def addpromo(interaction: discord.Interaction, name: str, duration: str, discount: app_commands.Range[int, 1, 100]):
    if not await manager_check(interaction): return
    match = re.fullmatch(r"\s*(\d+)\s*([dm])\s*", duration.lower())
    if not match or int(match.group(1)) < 1:
        await interaction.response.send_message("Срок укажи в формате 2d (дни) или 30m (минуты).", ephemeral=True); return
    amount, unit = int(match.group(1)), match.group(2)
    delta = timedelta(days=amount) if unit == "d" else timedelta(minutes=amount)
    expires = (datetime.now(timezone.utc) + delta).isoformat()
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("INSERT INTO promo_codes(name,discount,expires_at,created_by,created_at) VALUES(?,?,?,?,?)", (name.strip(), discount, expires, interaction.user.id, datetime.now(timezone.utc).isoformat()))
            await db.commit()
    except aiosqlite.IntegrityError:
        await interaction.response.send_message("Промокод с таким названием уже существует.", ephemeral=True); return
    await interaction.response.send_message(f"Промокод **{name}** создан: скидка **{discount}%**, действует до <t:{int(datetime.fromisoformat(expires).timestamp())}:F>.", ephemeral=True)

@bot.tree.command(name="delpromo", description="Удалить промокод")
async def delpromo(interaction: discord.Interaction, name: str):
    if not await manager_check(interaction): return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM promo_codes WHERE name=? COLLATE NOCASE", (name.strip(),))
        await db.commit()
    await interaction.response.send_message("Промокод удалён." if cur.rowcount else "Промокод не найден.", ephemeral=True)

bot.run(TOKEN)
