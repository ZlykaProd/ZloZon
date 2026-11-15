import os
import re
import asyncio
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from datetime import datetime, timezone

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
bot = commands.Bot(command_prefix="!", intents=intents)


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
        self.add_item(self.quantity)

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
            view=ConfirmOrderView(product, qty),
            ephemeral=True,
        )


class ConfirmOrderView(discord.ui.View):
    def __init__(self, product: dict, quantity: int):
        super().__init__(timeout=180)
        self.product = product
        self.quantity = quantity

    @discord.ui.button(label="Подтвердить заказ", style=discord.ButtonStyle.success, emoji="🛒")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        product = self.product
        total = product["price"] * self.quantity
        price_text = f'{money(product["price"])} за количество ({product["pack"]})'
        total_text = money(total)

        order_id = None
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                """INSERT INTO orders(user_id, username, product, quantity, price, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    interaction.user.id,
                    str(interaction.user),
                    product["name"],
                    self.quantity,
                    total_text,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            order_id = cur.lastrowid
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
                    await channel.send(embed=embed)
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
async def on_member_join(member: discord.Member):
    async with aiosqlite.connect(DB_PATH) as db:
        role_id = await get_setting(db, f"autorole:{member.guild.id}")
    if not role_id:
        return
    role = member.guild.get_role(int(role_id))
    if role is None:
        return
    try:
        await member.add_roles(role, reason="Автоматическая роль ZloZon")
    except discord.Forbidden:
        print(f"Нет прав выдать автороль {role_id} участнику {member.id}")
    except discord.HTTPException as exc:
        print(f"Ошибка выдачи автороли участнику {member.id}: {exc}")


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
        await db.commit()

    if not getattr(bot, "_synced", False):
        bot.add_view(BuyPanelView())
        bot.add_view(ReviewPanelView())
        await bot.tree.sync()
        bot._synced = True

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
    embed.set_footer(text="Настройки доступны модераторам с правом «Управлять сервером».")
    await interaction.response.send_message(embed=embed, ephemeral=True)

bot.run(TOKEN)
