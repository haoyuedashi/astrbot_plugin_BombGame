#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数字踩雷游戏插件 - 群友互动猜数字小游戏
AstrBot 4.x 兼容版本

功能特点:
- 群组共享会话，同群所有成员可参与
- 轮流点名机制，@当前玩家提醒
- 超时临时会话提醒（OneBot API）
- 踩雷排行榜 HTML 渲染
"""

import os
import json
import random
import asyncio
import time
from datetime import datetime
from typing import Dict, List, Optional
from dataclasses import dataclass, field, asdict

from astrbot.api import logger
from astrbot.api.star import Star, Context, register
from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.message_components import At, Plain

# 尝试导入 AiocqhttpMessageEvent 以获取 bot 实例（用于临时会话）
try:
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
except ImportError:
    AiocqhttpMessageEvent = None

# 插件目录
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
RANKING_TEMPLATE = os.path.join(PLUGIN_DIR, "bomb_ranking_template.html")


# ==================== 数据模型 ====================

@dataclass
class Participant:
    """游戏参与者"""
    user_id: str
    nickname: str
    join_time: float = field(default_factory=time.time)


@dataclass
class GameState:
    """游戏状态"""
    group_id: str
    bomb: int                                    # 雷区数字
    current_min: int                             # 当前最小值
    current_max: int                             # 当前最大值
    participants: List[Participant] = field(default_factory=list)  # 参与者列表
    current_turn: int = 0                        # 当前轮到的玩家索引
    status: str = "waiting"                      # waiting/playing/ended
    start_time: float = 0                        # 游戏开始时间
    creator_id: str = ""                         # 创建者
    umo: str = ""                                # unified_msg_origin
    last_input_time: float = 0                   # 上次输入时间
    reminded: bool = False                       # 是否已发送超时提醒


@dataclass
class PlayerStats:
    """玩家统计"""
    user_id: str
    nickname: str
    explode_count: int = 0      # 踩雷次数
    games_played: int = 0       # 参与游戏次数
    last_explode_time: float = 0


# ==================== 插件主类 ====================

@register("bomb_game", "AstrBot", "数字踩雷游戏", "1.0.0")
class BombGame(Star):
    """数字踩雷游戏插件"""

    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.context = context
        self.config = config  # 配置由框架自动注入
        
        # 游戏状态：{group_id: GameState}
        self.active_games: Dict[str, GameState] = {}
        
        # 排行榜数据：{group_id: {user_id: PlayerStats}}
        self.rankings: Dict[str, Dict[str, PlayerStats]] = {}
        
        # 超时检测任务
        self.timeout_tasks: Dict[str, asyncio.Task] = {}
        
        # Bot 实例（用于临时会话）
        self.bot = None
        
        # 数据目录
        self.data_dir = os.path.join("data", "plugin_data", "bomb_game")
        os.makedirs(self.data_dir, exist_ok=True)
        self.data_file = os.path.join(self.data_dir, "rankings.json")
        
        # 模板缓存
        self._template_cache: Dict[str, str] = {}
        
        self._load_data()
        logger.info("[踩雷游戏] 插件已加载")

    # ==================== 生命周期 ====================

    async def terminate(self):
        """插件终止"""
        # 取消所有超时任务
        for task in self.timeout_tasks.values():
            task.cancel()
        self._save_data()
        logger.info("[踩雷游戏] 插件已关闭")

    # ==================== 数据管理 ====================

    def _load_data(self):
        """加载排行榜数据"""
        if os.path.exists(self.data_file):
            try:
                with open(self.data_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    for group_id, players in data.items():
                        self.rankings[group_id] = {}
                        for user_id, stats in players.items():
                            self.rankings[group_id][user_id] = PlayerStats(**stats)
                logger.info("[踩雷游戏] 数据加载成功")
            except Exception as e:
                logger.error(f"[踩雷游戏] 数据加载失败: {e}")

    def _save_data(self):
        """保存排行榜数据"""
        try:
            data = {}
            for group_id, players in self.rankings.items():
                data[group_id] = {uid: asdict(stats) for uid, stats in players.items()}
            with open(self.data_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"[踩雷游戏] 数据保存失败: {e}")

    # ==================== 工具方法 ====================

    def _get_group_id(self, event: AstrMessageEvent) -> str:
        """获取群组ID"""
        if hasattr(event, 'message_obj') and hasattr(event.message_obj, 'group_id'):
            return str(event.message_obj.group_id) if event.message_obj.group_id else ""
        return ""

    def _get_user_info(self, event: AstrMessageEvent) -> tuple:
        """获取用户ID和昵称"""
        user_id = str(event.get_sender_id())
        nickname = "玩家"
        if hasattr(event, 'message_obj') and hasattr(event.message_obj, 'sender'):
            sender = event.message_obj.sender
            nickname = getattr(sender, 'card', '') or getattr(sender, 'nickname', '') or "玩家"
        return user_id, nickname

    def _is_admin(self, user_id: str) -> bool:
        """检查是否为管理员"""
        admin_ids = self.config.get("admin_ids", [])
        return user_id in admin_ids

    def _get_player_stats(self, group_id: str, user_id: str, nickname: str = "") -> PlayerStats:
        """获取玩家统计数据"""
        if group_id not in self.rankings:
            self.rankings[group_id] = {}
        if user_id not in self.rankings[group_id]:
            self.rankings[group_id][user_id] = PlayerStats(user_id=user_id, nickname=nickname)
        elif nickname:
            self.rankings[group_id][user_id].nickname = nickname
        return self.rankings[group_id][user_id]

    async def _capture_bot(self, event: AstrMessageEvent):
        """捕获 bot 实例用于发送临时会话"""
        if not self.bot:
            if AiocqhttpMessageEvent and isinstance(event, AiocqhttpMessageEvent):
                self.bot = event.bot
                logger.info("[踩雷游戏] 已捕获 Aiocqhttp bot 实例")
            elif hasattr(event, 'message_obj') and hasattr(event.message_obj, 'bot'):
                self.bot = event.message_obj.bot
                logger.info("[踩雷游戏] 已通过 message_obj 捕获 bot 实例")

    async def _send_private_reminder(self, group_id: str, user_id: str, game: GameState):
        """发送临时会话提醒"""
        try:
            if self.bot and hasattr(self.bot, 'send_private_msg'):
                await self.bot.send_private_msg(
                    user_id=int(user_id),
                    group_id=int(group_id),
                    message=f"⏰ 踩雷游戏等你输入！\n📊 范围: {game.current_min} - {game.current_max}\n💡 快回群里发个数字吧~"
                )
                logger.info(f"[踩雷游戏] 已向 {user_id} 发送临时会话提醒")
        except Exception as e:
            logger.error(f"[踩雷游戏] 临时会话发送失败: {e}")

    async def _load_template(self, template_path: str) -> str:
        """加载 HTML 模板"""
        if template_path in self._template_cache:
            return self._template_cache[template_path]
        
        if os.path.exists(template_path):
            try:
                with open(template_path, "r", encoding="utf-8") as f:
                    content = f.read()
                    self._template_cache[template_path] = content
                    return content
            except Exception as e:
                logger.error(f"[踩雷游戏] 模板加载失败: {e}")
        
        return "<h1>{{title}}</h1><p>模板加载失败</p>"

    # ==================== 超时处理 ====================

    async def _start_turn_timeout(self, group_id: str):
        """启动当前回合超时检测"""
        # 取消之前的超时任务
        task_key = f"turn_{group_id}"
        if task_key in self.timeout_tasks:
            self.timeout_tasks[task_key].cancel()
        
        # 启动新的超时任务
        task = asyncio.create_task(self._turn_timeout_handler(group_id))
        self.timeout_tasks[task_key] = task

    async def _turn_timeout_handler(self, group_id: str):
        """回合超时处理"""
        try:
            game = self.active_games.get(group_id)
            if not game or game.status != "playing":
                return
            
            turn_timeout = self.config.get("turn_timeout_seconds", 30)
            skip_timeout = self.config.get("skip_timeout_seconds", 30)
            
            # 第一阶段：等待回合超时
            await asyncio.sleep(turn_timeout)
            
            game = self.active_games.get(group_id)
            if not game or game.status != "playing":
                return
            
            # 检查是否已有新输入
            if time.time() - game.last_input_time < turn_timeout:
                return
            
            # 发送临时会话提醒
            current_player = game.participants[game.current_turn]
            await self._send_private_reminder(group_id, current_player.user_id, game)
            game.reminded = True
            
            # 第二阶段：等待跳过超时
            await asyncio.sleep(skip_timeout)
            
            game = self.active_games.get(group_id)
            if not game or game.status != "playing":
                return
            
            # 再次检查是否已有新输入
            if time.time() - game.last_input_time < skip_timeout:
                return
            
            # 跳到下一个玩家
            await self._skip_to_next_player(group_id)
            
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[踩雷游戏] 超时处理异常: {e}")

    async def _skip_to_next_player(self, group_id: str):
        """跳到下一个玩家"""
        game = self.active_games.get(group_id)
        if not game or game.status != "playing":
            return
        
        skipped_player = game.participants[game.current_turn]
        
        # 移动到下一个玩家
        game.current_turn = (game.current_turn + 1) % len(game.participants)
        game.last_input_time = time.time()
        game.reminded = False
        
        # 发送跳过通知
        next_player = game.participants[game.current_turn]
        
        chain = MessageChain()
        chain.message(f"⏭️ {skipped_player.nickname} 超时未回复，已跳过\n\n")
        chain.at(qq=next_player.user_id, name=next_player.nickname)
        chain.message(f" 轮到你了！\n📊 范围: {game.current_min} - {game.current_max}")
        
        await self.context.send_message(game.umo, chain)
        
        # 启动新的超时检测
        await self._start_turn_timeout(group_id)

    async def _start_game_timeout(self, group_id: str):
        """启动游戏总超时检测"""
        task_key = f"game_{group_id}"
        if task_key in self.timeout_tasks:
            self.timeout_tasks[task_key].cancel()
        
        task = asyncio.create_task(self._game_timeout_handler(group_id))
        self.timeout_tasks[task_key] = task

    async def _game_timeout_handler(self, group_id: str):
        """游戏总超时处理"""
        try:
            timeout_minutes = self.config.get("timeout_minutes", 10)
            await asyncio.sleep(timeout_minutes * 60)
            
            game = self.active_games.get(group_id)
            if game and game.status == "playing":
                await self._end_game_timeout(group_id)
                
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[踩雷游戏] 游戏超时处理异常: {e}")

    async def _end_game_timeout(self, group_id: str):
        """游戏超时结束"""
        game = self.active_games.get(group_id)
        if not game:
            return
        
        game.status = "ended"
        
        msg = (
            f"🕐 游戏超时结束！\n"
            f"🎯 答案是: {game.bomb}\n"
            f"👥 参与人数: {len(game.participants)}人\n"
            f"💡 下次再接再厉！"
        )
        
        await self.context.send_message(game.umo, MessageChain().message(msg))
        
        # 清理游戏
        self._cleanup_game(group_id)

    def _cleanup_game(self, group_id: str):
        """清理游戏资源"""
        if group_id in self.active_games:
            del self.active_games[group_id]
        
        # 取消相关的超时任务
        for key in [f"turn_{group_id}", f"game_{group_id}"]:
            if key in self.timeout_tasks:
                self.timeout_tasks[key].cancel()
                del self.timeout_tasks[key]

    # ==================== 游戏核心逻辑 ====================

    async def _start_game(self, group_id: str):
        """开始游戏"""
        game = self.active_games.get(group_id)
        if not game:
            return
        
        game.status = "playing"
        game.start_time = time.time()
        game.last_input_time = time.time()
        
        # 生成雷区数字
        min_range = self.config.get("min_range", 0)
        max_range = self.config.get("max_range", 1000)
        game.bomb = random.randint(min_range, max_range)
        game.current_min = min_range
        game.current_max = max_range
        
        # 记录所有参与者的游戏次数
        for p in game.participants:
            stats = self._get_player_stats(group_id, p.user_id, p.nickname)
            stats.games_played += 1
        self._save_data()
        
        # 发送开始消息
        first_player = game.participants[0]
        participants_str = "、".join([p.nickname for p in game.participants])
        
        chain = MessageChain()
        chain.message(
            f"🎮 踩雷游戏开始！\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"📊 范围: {game.current_min} - {game.current_max}\n"
            f"👥 参与者: {participants_str}\n"
            f"⏰ 超时: {self.config.get('timeout_minutes', 10)}分钟\n"
            f"━━━━━━━━━━━━━━━━\n\n"
        )
        chain.at(qq=first_player.user_id, name=first_player.nickname)
        chain.message(f" 你是第一个！请输入 {game.current_min} - {game.current_max} 之间的数字")
        
        await self.context.send_message(game.umo, chain)
        
        # 启动超时检测
        await self._start_turn_timeout(group_id)
        await self._start_game_timeout(group_id)

    async def _handle_number_input(self, event: AstrMessageEvent, number: int) -> bool:
        """处理数字输入，返回是否处理了该消息"""
        group_id = self._get_group_id(event)
        game = self.active_games.get(group_id)
        
        if not game or game.status != "playing":
            return False
        
        user_id, nickname = self._get_user_info(event)
        
        # 检查是否是当前轮到的玩家
        current_player = game.participants[game.current_turn]
        if current_player.user_id != user_id:
            # 不是当前玩家，忽略
            return False
        
        # 更新输入时间
        game.last_input_time = time.time()
        game.reminded = False
        
        # 校验数字范围
        if number <= game.current_min or number >= game.current_max:
            await self.context.send_message(
                game.umo, 
                MessageChain().message(f"❌ 数字需在 {game.current_min + 1} - {game.current_max - 1} 之间")
            )
            return True
        
        # 判断是否踩雷
        if number == game.bomb:
            # 踩雷！
            await self._handle_explode(event, game, user_id, nickname)
        elif number > game.bomb:
            # 缩小上限
            game.current_max = number
            await self._notify_next_player(event, game, f"⬇️ 范围缩小: {game.current_min} - {game.current_max}")
        else:
            # 缩小下限
            game.current_min = number
            await self._notify_next_player(event, game, f"⬆️ 范围缩小: {game.current_min} - {game.current_max}")
        
        return True


    async def _handle_explode(self, event: AstrMessageEvent, game: GameState, user_id: str, nickname: str):
        """处理踩雷"""
        group_id = self._get_group_id(event)
        
        # 更新统计
        stats = self._get_player_stats(group_id, user_id, nickname)
        stats.explode_count += 1
        stats.last_explode_time = time.time()
        self._save_data()
        
        # 计算游戏时长
        duration = time.time() - game.start_time
        minutes = int(duration // 60)
        seconds = int(duration % 60)
        
        # 随机选择惩罚文案
        punish_texts = self.config.get("punish_texts", ["💥 BOOM！你踩雷了！"])
        punish_text = random.choice(punish_texts)
        
        # 发送结果
        chain = MessageChain()
        chain.message("💥💥💥 踩雷了！💥💥💥\n\n")
        chain.at(qq=user_id, name=nickname)
        chain.message(
            f" {nickname} 踩中了雷区！\n\n"
            f"🎯 答案是: {game.bomb}\n\n"
            f"😈 惩罚: {punish_text}\n\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"📊 本局参与: {len(game.participants)}人\n"
            f"⏱️ 用时: {minutes}分{seconds}秒\n"
            f"🏆 {nickname} 累计踩雷: {stats.explode_count}次"
        )
        
        await self.context.send_message(game.umo, chain)
        
        # 结束游戏
        game.status = "ended"
        self._cleanup_game(group_id)

    async def _notify_next_player(self, event: AstrMessageEvent, game: GameState, range_msg: str):
        """通知下一个玩家"""
        group_id = self._get_group_id(event)
        
        # 移动到下一个玩家
        game.current_turn = (game.current_turn + 1) % len(game.participants)
        next_player = game.participants[game.current_turn]
        
        chain = MessageChain()
        chain.message(f"{range_msg}\n\n")
        chain.at(qq=next_player.user_id, name=next_player.nickname)
        chain.message(f" 轮到你了！请输入 {game.current_min + 1} - {game.current_max - 1} 之间的数字")
        
        await self.context.send_message(game.umo, chain)
        
        # 重新启动超时检测
        await self._start_turn_timeout(group_id)

    # ==================== 指令：#踩雷 ====================

    @filter.command("踩雷")
    async def cmd_create_game(self, event: AstrMessageEvent):
        """创建踩雷游戏"""
        group_id = self._get_group_id(event)
        if not group_id:
            yield event.plain_result("❌ 此功能仅限群聊使用")
            return
        
        # 捕获 bot 实例
        await self._capture_bot(event)
        
        # 检查是否已有进行中的游戏
        if group_id in self.active_games:
            game = self.active_games[group_id]
            if game.status == "waiting":
                yield event.plain_result(f"⏳ 已有游戏等待中，发送 💣 加入\n👥 当前人数: {len(game.participants)}/{self.config.get('min_players', 8)}")
            else:
                yield event.plain_result("⚠️ 本群已有游戏进行中")
            return
        
        user_id, nickname = self._get_user_info(event)
        
        # 创建新游戏
        game = GameState(
            group_id=group_id,
            bomb=0,
            current_min=self.config.get("min_range", 0),
            current_max=self.config.get("max_range", 1000),
            creator_id=user_id,
            umo=event.unified_msg_origin
        )
        
        # 创建者自动加入
        game.participants.append(Participant(user_id=user_id, nickname=nickname))
        
        self.active_games[group_id] = game
        
        min_players = self.config.get("min_players", 2)
        max_players = self.config.get("max_players", 12)
        yield event.plain_result(
            f"🎮 踩雷游戏已创建！\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"📊 范围: {game.current_min} - {game.current_max}\n"
            f"👥 人数限制: {min_players}-{max_players}人\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"✅ {nickname} 已加入 (1人)\n\n"
            f"💡 发送 💣 加入游戏\n"
            f"💡 发送 踩雷开始 开始游戏"
        )

    # ==================== 监听消息 ====================

    @filter.command("踩雷开始")
    async def cmd_start_game(self, event: AstrMessageEvent):
        """手动开始踩雷游戏"""
        group_id = self._get_group_id(event)
        if not group_id:
            yield event.plain_result("❌ 此功能仅限群聊使用")
            return
        
        game = self.active_games.get(group_id)
        if not game:
            yield event.plain_result("❌ 本群没有等待中的游戏，请先发送 踩雷 创建游戏")
            return
        
        if game.status != "waiting":
            yield event.plain_result("❌ 游戏已经开始了")
            return
        
        user_id, nickname = self._get_user_info(event)
        
        # 检查权限：创建者或管理员可以开始
        if game.creator_id != user_id and not self._is_admin(user_id):
            yield event.plain_result("❌ 只有游戏创建者或管理员可以开始游戏")
            return
        
        # 检查最少人数
        min_players = self.config.get("min_players", 2)
        if len(game.participants) < min_players:
            yield event.plain_result(f"❌ 人数不足，至少需要 {min_players} 人才能开始")
            return
        
        yield event.plain_result(f"🚀 {nickname} 启动了游戏！")
        await self._start_game(group_id)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """监听所有消息"""
        text = event.message_str.strip() if event.message_str else ""
        if not text:
            return
        
        group_id = self._get_group_id(event)
        if not group_id:
            return
        
        # 捕获 bot 实例
        await self._capture_bot(event)
        
        user_id, nickname = self._get_user_info(event)
        game = self.active_games.get(group_id)
        
        # 处理 💣 加入
        if "💣" in text and game and game.status == "waiting":
            # 检查是否已加入
            for p in game.participants:
                if p.user_id == user_id:
                    yield event.plain_result("❌ 你已经加入了")
                    return
            
            # 检查人数上限
            max_players = self.config.get("max_players", 12)
            if len(game.participants) >= max_players:
                yield event.plain_result(f"❌ 人数已满 ({max_players}人)")
                return
            
            # 加入游戏
            game.participants.append(Participant(user_id=user_id, nickname=nickname))
            current_count = len(game.participants)
            
            yield event.plain_result(f"✅ {nickname} 加入成功 ({current_count}人)")
            return
        
        # 处理退出
        if text == "踩雷不玩了" and game:
            # 查找玩家
            for i, p in enumerate(game.participants):
                if p.user_id == user_id:
                    game.participants.pop(i)
                    
                    if game.status == "playing":
                        # 游戏进行中，调整当前回合
                        if i < game.current_turn:
                            game.current_turn -= 1
                        elif i == game.current_turn:
                            game.current_turn = game.current_turn % max(1, len(game.participants))
                            if game.participants:
                                await self._start_turn_timeout(group_id)
                    
                    # 检查人数
                    if len(game.participants) < 2:
                        game.status = "ended"
                        self._cleanup_game(group_id)
                        yield event.plain_result(f"👋 {nickname} 退出了游戏\n\n⚠️ 人数不足，游戏结束")
                    else:
                        yield event.plain_result(f"👋 {nickname} 退出了游戏\n👥 剩余: {len(game.participants)}人")
                    return
            
            yield event.plain_result("❌ 你不在游戏中")
            return
        
        # 处理数字输入（游戏进行中）
        if game and game.status == "playing":
            try:
                number = int(text)
                # 调用处理数字输入
                await self._handle_number_input(event, number)
            except ValueError:
                # 不是数字，忽略
                pass

    # ==================== 指令：#踩雷结束 ====================

    @filter.command("踩雷结束")
    async def cmd_end_game(self, event: AstrMessageEvent):
        """管理员强制结束游戏"""
        group_id = self._get_group_id(event)
        if not group_id:
            yield event.plain_result("❌ 此功能仅限群聊使用")
            return
        
        user_id, nickname = self._get_user_info(event)
        
        # 检查权限
        if not self._is_admin(user_id):
            game = self.active_games.get(group_id)
            if not game or game.creator_id != user_id:
                yield event.plain_result("❌ 只有管理员或游戏创建者可以结束游戏")
                return
        
        game = self.active_games.get(group_id)
        if not game:
            yield event.plain_result("❌ 本群没有进行中的游戏")
            return
        
        bomb = game.bomb if game.status == "playing" else "未开始"
        
        self._cleanup_game(group_id)
        
        yield event.plain_result(
            f"🛑 游戏已被 {nickname} 强制结束\n"
            f"🎯 答案是: {bomb}"
        )

    # ==================== 指令：#踩雷答案 ====================

    @filter.command("踩雷答案")
    async def cmd_show_answer(self, event: AstrMessageEvent):
        """管理员偷看答案（私聊回复）"""
        group_id = self._get_group_id(event)
        if not group_id:
            yield event.plain_result("❌ 此功能仅限群聊使用")
            return
        
        user_id, nickname = self._get_user_info(event)
        
        # 检查权限
        if not self._is_admin(user_id):
            yield event.plain_result("❌ 只有管理员可以查看答案")
            return
        
        game = self.active_games.get(group_id)
        if not game:
            yield event.plain_result("❌ 本群没有进行中的游戏")
            return
        
        if game.status != "playing":
            yield event.plain_result("❌ 游戏尚未开始")
            return
        
        # 尝试私聊发送答案
        try:
            if self.bot and hasattr(self.bot, 'send_private_msg'):
                await self.bot.send_private_msg(
                    user_id=int(user_id),
                    message=f"🔒 踩雷答案: {game.bomb}\n📊 范围: {game.current_min} - {game.current_max}"
                )
                yield event.plain_result("🔒 答案已私聊发送给你")
            else:
                # 无法私聊，在群里小字提示
                yield event.plain_result(f"🔒 答案: {game.bomb}（仅管理员可见）")
        except Exception as e:
            logger.error(f"[踩雷游戏] 私聊发送失败: {e}")
            yield event.plain_result(f"🔒 答案: {game.bomb}（私聊发送失败）")

    # ==================== 指令：#踩雷排行 ====================

    @filter.command("踩雷排行")
    async def cmd_ranking(self, event: AstrMessageEvent):
        """查看踩雷排行榜"""
        group_id = self._get_group_id(event)
        if not group_id:
            yield event.plain_result("❌ 此功能仅限群聊使用")
            return
        
        if group_id not in self.rankings or not self.rankings[group_id]:
            yield event.plain_result("📊 暂无排行数据，快来玩一局吧！")
            return
        
        # 按踩雷次数排序
        sorted_players = sorted(
            self.rankings[group_id].values(),
            key=lambda x: x.explode_count,
            reverse=True
        )[:10]  # 前10名
        
        try:
            # 尝试 HTML 渲染
            template = await self._load_template(RANKING_TEMPLATE)
            
            # 生成排行榜 HTML
            ranking_html = ""
            for i, player in enumerate(sorted_players, 1):
                rank_class = str(i) if i <= 3 else "other"
                avatar_url = f"http://q1.qlogo.cn/g?b=qq&nk={player.user_id}&s=100"
                
                ranking_html += f"""
                <div class="ranking-item">
                    <img class="avatar" src="{avatar_url}" alt="头像">
                    <div class="rank rank-{rank_class}">{i}</div>
                    <div class="info">
                        <div class="name">{player.nickname}</div>
                        <p class="value">💣 踩雷 {player.explode_count} 次 | 🎮 参与 {player.games_played} 局</p>
                    </div>
                </div>
                """
            
            html_content = template.replace("{{title}}", "💣 踩雷排行榜")
            html_content = html_content.replace("{{page}}", "1")
            html_content = html_content.replace("{{total_pages}}", "1")
            
            import re
            html_content = re.sub(
                r'<div class="ranking-list">(.*?)</div>\s*<div class="footer">',
                f'<div class="ranking-list">{ranking_html}</div>\n        <div class="footer">',
                html_content,
                flags=re.DOTALL
            )
            
            # 修改 footer
            html_content = html_content.replace(
                "宝宝市场 v2.3.0 | Powered by AstrBot",
                "踩雷游戏 v1.0.0 | Powered by AstrBot"
            )
            
            url = await self.html_render(html_content, {})
            yield event.image_result(url)
            
        except Exception as e:
            logger.error(f"[踩雷游戏] 排行榜渲染失败: {e}，使用纯文本")
            
            # 纯文本兜底
            lines = ["💣 踩雷排行榜 TOP10", "━━━━━━━━━━━━━━━━"]
            for i, player in enumerate(sorted_players, 1):
                medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else f"{i}."
                lines.append(f"{medal} {player.nickname} | 踩雷 {player.explode_count}次 | {player.games_played}局")
            
            yield event.plain_result("\n".join(lines))
