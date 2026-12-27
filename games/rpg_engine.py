"""
games/rpg_engine.py — Motor de RPG de Turno

Ponto 4 do Roadmap v2: Módulo de Jogos — RPG

Sistema completo de RPG por turno com:
  - Estado estruturado (personagem, inventário, missões, mundo)
  - Sistema de combate por turnos com stats e habilidades
  - Progressão de personagem (XP, níveis, atributos)
  - Inventário com equipamentos e itens consumíveis
  - Sistema de missões com objetivos rastreáveis
  - Narrativa gerada pelo Claude (eventos, NPCs, descrições)
  - Persistência de save em disco
  - Modo interativo via CLI do Órion

O estado do jogo é mantido como JSON estruturado —
o Claude recebe o estado + ação do jogador e decide
o resultado narrativo + mudanças de estado.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from utils.logger import get_logger

logger = get_logger("orion.games.rpg")


@dataclass
class Stats:
    hp: int = 100
    max_hp: int = 100
    mp: int = 50
    max_mp: int = 50
    attack: int = 10
    defense: int = 5
    speed: int = 8
    luck: int = 5
    level: int = 1
    xp: int = 0
    xp_next: int = 100

    def is_alive(self) -> bool:
        return self.hp > 0

    def gain_xp(self, amount: int) -> list[str]:
        """Adiciona XP e sobe de nível se necessário. Retorna lista de eventos."""
        events = []
        self.xp += amount
        while self.xp >= self.xp_next:
            self.xp -= self.xp_next
            self.level += 1
            self.xp_next = int(self.xp_next * 1.5)
            self.max_hp += 15
            self.hp = self.max_hp
            self.max_mp += 8
            self.mp = self.max_mp
            self.attack += 3
            self.defense += 2
            self.speed += 1
            events.append(f"LEVEL UP! Agora nível {self.level}.")
        return events

    def hp_percent(self) -> float:
        return self.hp / max(self.max_hp, 1)


@dataclass
class Item:
    id: str
    name: str
    item_type: str
    description: str = ""
    value: int = 0
    effect: dict = field(default_factory=dict)
    quantity: int = 1

    def use_effect_str(self) -> str:
        parts = []
        for stat, val in self.effect.items():
            parts.append(f"{stat}: {'+' if val > 0 else ''}{val}")
        return ", ".join(parts)


@dataclass
class Enemy:
    id: str
    name: str
    description: str = ""
    hp: int = 30
    max_hp: int = 30
    attack: int = 5
    defense: int = 2
    speed: int = 5
    xp_reward: int = 20
    gold_reward: int = 10
    loot: list = field(default_factory=list)
    abilities: list = field(default_factory=list)

    def is_alive(self) -> bool:
        return self.hp > 0

    def take_damage(self, dmg: int) -> int:
        actual = max(1, dmg - self.defense)
        self.hp = max(0, self.hp - actual)
        return actual


@dataclass
class Quest:
    id: str
    title: str
    description: str
    objectives: list = field(default_factory=list)
    rewards: dict = field(default_factory=dict)
    status: str = "active"
    location: str = ""


@dataclass
class WorldState:
    current_location: str = "Aldeia de Início"
    time_of_day: str = "manhã"
    weather: str = "claro"
    visited: list = field(default_factory=list)
    npcs_met: list = field(default_factory=list)
    flags: dict = field(default_factory=dict)


@dataclass
class Character:
    name: str = "Herói"
    class_name: str = "Guerreiro"
    race: str = "Humano"
    stats: Stats = field(default_factory=Stats)
    inventory: list = field(default_factory=list)
    gold: int = 50
    equipped: dict = field(default_factory=dict)
    quests: list = field(default_factory=list)
    skills: list = field(default_factory=list)
    backstory: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )

    def add_item(self, item: Item) -> None:
        for inv_item in self.inventory:
            if inv_item.id == item.id and inv_item.item_type == "potion":
                inv_item.quantity += item.quantity
                return
        self.inventory.append(item)

    def remove_item(self, item_id: str, qty: int = 1) -> bool:
        for item in self.inventory:
            if item.id == item_id:
                item.quantity -= qty
                if item.quantity <= 0:
                    self.inventory.remove(item)
                return True
        return False

    def get_item(self, item_id: str) -> Optional[Item]:
        return next((i for i in self.inventory if i.id == item_id), None)

    def total_attack(self) -> int:
        bonus = 0
        if "weapon" in self.equipped:
            item = self.get_item(self.equipped["weapon"])
            if item:
                bonus += item.effect.get("attack", 0)
        return self.stats.attack + bonus

    def total_defense(self) -> int:
        bonus = 0
        if "armor" in self.equipped:
            item = self.get_item(self.equipped["armor"])
            if item:
                bonus += item.effect.get("defense", 0)
        return self.stats.defense + bonus


@dataclass
class GameSave:
    save_id: str
    character: Character
    world: WorldState
    combat: Optional[dict] = None
    history: list = field(default_factory=list)
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )


class CombatSystem:
    """Sistema de combate por turnos completo."""

    def __init__(self):
        self._in_combat = False
        self._enemy: Optional[Enemy] = None
        self._turn = 0

    def start_combat(self, enemy: Enemy) -> str:
        self._in_combat = True
        self._enemy = enemy
        self._turn = 0
        return (
            f"⚔️  COMBATE INICIADO!\n"
            f"{enemy.name} aparece! {enemy.description}\n"
            f"HP: {enemy.hp}/{enemy.max_hp}"
        )

    def player_action(self, char: Character, action: str) -> dict:
        """Processa ação do jogador no combate."""
        if not self._in_combat or not self._enemy:
            return {"valid": False, "message": "Sem combate ativo."}

        self._turn += 1
        events = []
        loot = []
        xp_gained = 0
        gold = 0

        action = action.lower().strip()

        if action in ("atacar", "attack", "a"):
            base = char.total_attack()
            crit = random.random() < 0.1 + char.stats.luck * 0.01
            dmg = int(base * (1.5 if crit else 1.0) * random.uniform(0.85, 1.15))
            actual = self._enemy.take_damage(dmg)
            msg = f"Você atacou {self._enemy.name}"
            if crit:
                msg += " (CRÍTICO!)"
            msg += f" causando {actual} de dano. HP: {self._enemy.hp}/{self._enemy.max_hp}"
            events.append(msg)

        elif action in ("defender", "defend", "d"):
            char.stats.defense += 3
            events.append("Você assumiu postura defensiva. +3 defesa neste turno.")

        elif action.startswith("habilidade") or action.startswith("skill"):
            if char.stats.mp >= 10:
                char.stats.mp -= 10
                dmg = int(char.total_attack() * 1.8)
                actual = self._enemy.take_damage(dmg)
                events.append(
                    f"Habilidade especial! {actual} de dano mágico em {self._enemy.name}. "
                    f"MP: {char.stats.mp}/{char.stats.max_mp}"
                )
            else:
                events.append("MP insuficiente para usar habilidade!")

        elif action.startswith("item") or action.startswith("usar"):
            parts = action.split(maxsplit=1)
            item_name = parts[1] if len(parts) > 1 else ""
            potion = next(
                (
                    i
                    for i in char.inventory
                    if item_name.lower() in i.name.lower() and i.item_type == "potion"
                ),
                None,
            )
            if potion:
                for stat, val in potion.effect.items():
                    if hasattr(char.stats, stat):
                        current = getattr(char.stats, stat)
                        max_val = getattr(char.stats, f"max_{stat}", current + 999)
                        setattr(char.stats, stat, min(current + val, max_val))
                char.remove_item(potion.id)
                events.append(f"Usou {potion.name}! {potion.use_effect_str()}")
            else:
                events.append(f"Item não encontrado: {item_name}")

        elif action in ("fugir", "flee", "f"):
            chance = 0.3 + char.stats.speed * 0.05
            if random.random() < chance:
                self._in_combat = False
                return {
                    "valid": True,
                    "fled": True,
                    "message": "Você escapou do combate!",
                    "combat_over": True,
                }
            else:
                events.append("Tentou fugir, mas não conseguiu!")

        else:
            return {"valid": False, "message": f"Ação desconhecida: '{action}'"}

        if not self._enemy.is_alive():
            xp_gained = self._enemy.xp_reward
            gold = self._enemy.gold_reward
            loot = self._enemy.loot[:]
            level_events = char.stats.gain_xp(xp_gained)
            char.gold += gold
            for item_data in loot:
                char.add_item(Item(**item_data))
            self._in_combat = False
            return {
                "valid": True,
                "combat_over": True,
                "victory": True,
                "message": "\n".join(events),
                "xp_gained": xp_gained,
                "gold": gold,
                "loot": [i["name"] for i in loot],
                "level_up": level_events,
            }

        enemy_dmg = max(1, self._enemy.attack - char.total_defense())
        enemy_dmg = int(enemy_dmg * random.uniform(0.9, 1.1))
        char.stats.hp = max(0, char.stats.hp - enemy_dmg)
        events.append(
            f"{self._enemy.name} atacou causando {enemy_dmg} de dano. "
            f"Seu HP: {char.stats.hp}/{char.stats.max_hp}"
        )

        if not char.stats.is_alive():
            self._in_combat = False
            return {
                "valid": True,
                "combat_over": True,
                "victory": False,
                "message": "\n".join(events) + "\n💀 Você foi derrotado!",
            }

        if action in ("defender", "defend", "d"):
            char.stats.defense -= 3

        return {
            "valid": True,
            "combat_over": False,
            "message": "\n".join(events),
            "player_hp": char.stats.hp,
            "enemy_hp": self._enemy.hp,
        }

    @property
    def in_combat(self) -> bool:
        return self._in_combat

    @property
    def enemy(self) -> Optional[Enemy]:
        return self._enemy

    def combat_status(self) -> str:
        if not self._in_combat or not self._enemy:
            return "Sem combate ativo."
        e = self._enemy
        return (
            f"⚔️  {e.name} — HP: {e.hp}/{e.max_hp}\n"
            f"Ações: atacar | defender | habilidade | item <nome> | fugir"
        )


class RPGEngine:
    """
    Motor de RPG de turno completo.
    Combina estado estruturado com narrativa gerada pelo Claude.

    Uso:
        rpg = RPGEngine(settings, llm)
        await rpg.initialize()

        # Criar personagem
        await rpg.create_character("Arthur", "Guerreiro")

        # Jogar
        result = await rpg.action("explorar a floresta")
        print(result["narrative"])

        # Combate
        result = await rpg.action("atacar")
        print(result["narrative"])
    """

    MAX_HISTORY = 20

    def __init__(self, settings, llm):
        self.settings = settings
        self._llm = llm
        self._save: Optional[GameSave] = None
        self._combat = CombatSystem()
        self._saves_dir = Path(settings.memory.db_path).parent / "rpg_saves"

    async def initialize(self) -> None:
        self._saves_dir.mkdir(parents=True, exist_ok=True)
        logger.info("RPG Engine inicializado")

    async def create_character(
        self,
        name: str,
        class_name: str = "Guerreiro",
        race: str = "Humano",
        backstory: str = "",
    ) -> dict:
        """Cria novo personagem e inicia a aventura."""
        stats_by_class = {
            "Guerreiro": Stats(hp=120, max_hp=120, attack=15, defense=8, speed=6),
            "Mago": Stats(hp=70, max_hp=70, mp=100, max_mp=100, attack=8, defense=3, speed=7),
            "Arqueiro": Stats(hp=90, max_hp=90, attack=12, defense=5, speed=12),
            "Clérigo": Stats(hp=100, max_hp=100, mp=80, max_mp=80, attack=8, defense=7, speed=5),
            "Ladino": Stats(hp=85, max_hp=85, attack=10, defense=4, speed=15, luck=15),
        }
        stats = stats_by_class.get(class_name, Stats())
        char = Character(
            name=name,
            class_name=class_name,
            race=race,
            stats=stats,
            backstory=backstory,
        )
        starter_items = {
            "Guerreiro": [
                Item("sword", "Espada de Ferro", "weapon", "Espada básica", 10, {"attack": 5})
            ],
            "Mago": [
                Item(
                    "staff",
                    "Cajado de Madeira",
                    "weapon",
                    "Cajado mágico",
                    8,
                    {"attack": 3, "mp": 10},
                )
            ],
            "Arqueiro": [
                Item("bow", "Arco Curto", "weapon", "Arco básico", 8, {"attack": 4, "speed": 2})
            ],
            "Clérigo": [
                Item("mace", "Maça Sagrada", "weapon", "Arma sagrada", 9, {"attack": 4, "hp": 10})
            ],
            "Ladino": [
                Item("dagger", "Adaga", "weapon", "Adaga leve", 7, {"attack": 3, "speed": 3})
            ],
        }
        for item in starter_items.get(class_name, []):
            char.add_item(item)
        char.add_item(
            Item(
                "potion_hp", "Poção de Vida", "potion", "Restaura 30 HP", 15, {"hp": 30}, quantity=3
            )
        )

        world = WorldState()
        import hashlib
        import time

        save_id = hashlib.sha256(f"{name}:{time.time()}".encode()).hexdigest()[:8]
        self._save = GameSave(save_id=save_id, character=char, world=world)

        intro = await self._llm.complete(
            system=self._system_prompt(),
            user=(
                f"Crie uma introdução épica e imersiva para este personagem:\n"
                f"Nome: {name}\nClasse: {class_name}\nRaça: {race}\n"
                f"Histórico: {backstory or 'desconhecido'}\n"
                f"Localização inicial: {world.current_location}\n\n"
                "A introdução deve situar o personagem no mundo, descrever o cenário "
                "ao redor e dar ao jogador 3 opções de ação numeradas. "
                "Máximo 150 palavras. Em português."
            ),
            json_mode=False,
            temperature=0.8,
        )
        self._add_history("system", intro)
        await self._save_game()
        return {
            "success": True,
            "save_id": save_id,
            "character": {
                "name": name,
                "class": class_name,
                "race": race,
                "hp": stats.hp,
                "mp": stats.mp,
            },
            "narrative": intro,
        }

    async def action(self, player_input: str) -> dict:
        """
        Processa ação do jogador.
        Detecta automaticamente se é combate ou exploração.
        """
        if not self._save:
            return {"error": "Sem personagem ativo. Use /rpg novo <nome>"}

        char = self._save.character
        world = self._save.world

        if self._combat.in_combat:
            return await self._handle_combat_action(player_input)

        if any(
            w in player_input.lower()
            for w in ["atacar", "lutar", "combat", "fight", "matar", "kill"]
        ):
            return await self._trigger_combat(player_input)

        return await self._handle_narrative_action(player_input)

    async def _handle_combat_action(self, action: str) -> dict:
        char = self._save.character
        result = self._combat.player_action(char, action)

        if not result["valid"]:
            return {"narrative": result["message"], "combat": True}

        narrative = result["message"]

        if result.get("combat_over"):
            if result.get("victory"):
                loot_str = ", ".join(result.get("loot", [])) or "nenhum"
                summary = (
                    f"\n🏆 Vitória! XP +{result.get('xp_gained', 0)} | "
                    f"Ouro +{result.get('gold', 0)} | Loot: {loot_str}"
                )
                for ev in result.get("level_up", []):
                    summary += f"\n🌟 {ev}"
                narrative += summary

                post = await self._llm.complete(
                    system=self._system_prompt(),
                    user=(
                        f"{self._context_str()}\n\n"
                        f"O jogador derrotou {self._combat.enemy.name}. "
                        "Descreva em 2-3 frases a cena pós-combate e ofereça opções do que fazer a seguir."
                    ),
                    json_mode=False,
                    temperature=0.7,
                )
                narrative += f"\n\n{post}"
            else:
                narrative += "\n\nGame Over. Use /rpg load para continuar de um save."

        self._add_history("player", action)
        self._add_history("game", narrative[:300])
        await self._save_game()

        return {
            "narrative": narrative,
            "combat": True,
            "combat_over": result.get("combat_over", False),
            "hp": char.stats.hp,
            "enemy_hp": self._combat.enemy.hp if not result.get("combat_over") else 0,
        }

    async def _trigger_combat(self, player_input: str) -> dict:
        """Cria um inimigo contextual e inicia combate."""
        world = self._save.world
        char = self._save.character

        enemy_data = await self._llm.complete(
            system=(
                "Você é um gerador de inimigos para RPG. "
                "Retorne JSON com: id, name, description, hp, attack, defense, "
                "speed, xp_reward, gold_reward, loot (lista de itens simples). "
                "Ajuste dificuldade ao nível do jogador."
            ),
            user=(
                f"Localização: {world.current_location}\n"
                f"Nível do jogador: {char.stats.level}\n"
                f"Contexto: {player_input}\n"
                "Gere um inimigo adequado."
            ),
            json_mode=True,
            temperature=0.7,
        )
        try:
            if isinstance(enemy_data, str):
                enemy_data = json.loads(enemy_data)
            loot = []
            for item in enemy_data.get("loot", [])[:2]:
                if isinstance(item, dict):
                    loot.append(
                        {
                            "id": item.get("id", "item_drop"),
                            "name": item.get("name", "Item"),
                            "item_type": item.get("item_type", "misc"),
                            "description": item.get("description", ""),
                            "value": item.get("value", 5),
                            "effect": item.get("effect", {}),
                            "quantity": 1,
                        }
                    )
            enemy = Enemy(
                id=enemy_data.get("id", "enemy"),
                name=enemy_data.get("name", "Inimigo"),
                description=enemy_data.get("description", ""),
                hp=enemy_data.get("hp", 30 + char.stats.level * 5),
                max_hp=enemy_data.get("hp", 30 + char.stats.level * 5),
                attack=enemy_data.get("attack", char.stats.attack // 2 + 2),
                defense=enemy_data.get("defense", 2),
                speed=enemy_data.get("speed", 5),
                xp_reward=enemy_data.get("xp_reward", 20 + char.stats.level * 5),
                gold_reward=enemy_data.get("gold_reward", 10 + char.stats.level * 3),
                loot=loot,
            )
        except Exception as e:
            logger.debug(f"Enemy gen fallback: {e}")
            enemy = Enemy(
                id="goblin",
                name="Goblin",
                description="Um goblin agressivo.",
                hp=25 + char.stats.level * 3,
                max_hp=25 + char.stats.level * 3,
                attack=max(3, char.stats.attack // 2),
                defense=2,
                xp_reward=20,
                gold_reward=8,
            )

        narrative = self._combat.start_combat(enemy)
        self._add_history("game", narrative)
        await self._save_game()
        return {"narrative": narrative, "combat": True, "combat_over": False}

    async def _handle_narrative_action(self, player_input: str) -> dict:
        """Processa ação não-combate via LLM."""
        char = self._save.character
        world = self._save.world

        lower = player_input.lower().strip()
        if lower in ("inventário", "inventario", "inv", "i"):
            return {"narrative": self._inventory_display(), "combat": False}
        if lower in ("status", "stats", "s"):
            return {"narrative": self._status_display(), "combat": False}
        if lower in ("missões", "missoes", "quests", "q"):
            return {"narrative": self._quests_display(), "combat": False}

        response = await self._llm.complete(
            system=self._system_prompt(),
            user=(
                f"{self._context_str()}\n\n"
                f"Ação do jogador: {player_input}\n\n"
                "Responda de forma narrativa e imersiva (máximo 120 palavras). "
                "Descreva o resultado da ação, o que acontece no mundo, "
                "e termine com 2-3 opções numeradas do que o jogador pode fazer a seguir. "
                "Se a ação envolver encontrar itens, NPCs ou locais, incorpore-os naturalmente."
            ),
            json_mode=False,
            temperature=0.75,
        )

        times = ["manhã", "tarde", "noite"]
        idx = times.index(world.time_of_day)
        world.time_of_day = times[(idx + 1) % 3]

        if world.current_location not in world.visited:
            world.visited.append(world.current_location)

        self._add_history("player", player_input)
        self._add_history("game", response[:300])
        await self._save_game()

        return {
            "narrative": response,
            "combat": False,
            "location": world.current_location,
            "time": world.time_of_day,
            "hp": char.stats.hp,
            "mp": char.stats.mp,
        }

    async def save_game(self, slot: str = "auto") -> str:
        if not self._save:
            return "Sem personagem ativo."
        await self._save_game(slot)
        return f"Jogo salvo no slot '{slot}'."

    async def load_game(self, slot: str = "auto") -> bool:
        path = self._saves_dir / f"{slot}.json"
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text())
            char_data = data["character"]
            stats_data = char_data.pop("stats")
            char_data["stats"] = Stats(**stats_data)
            char_data["inventory"] = [Item(**i) for i in char_data.get("inventory", [])]
            char_data["quests"] = [Quest(**q) for q in char_data.get("quests", [])]
            world_data = data["world"]
            self._save = GameSave(
                save_id=data.get("save_id", "?"),
                character=Character(**char_data),
                world=WorldState(**world_data),
                history=data.get("history", []),
            )
            logger.info(f"Save carregado: {slot}")
            return True
        except Exception as e:
            logger.error(f"Load save: {e}")
            return False

    async def _save_game(self, slot: str = "auto") -> None:
        if not self._save:
            return
        self._save.updated_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        path = self._saves_dir / f"{slot}.json"
        try:
            data = asdict(self._save)
            path.write_text(json.dumps(data, indent=2, default=str))
        except Exception as e:
            logger.error(f"Save game: {e}")

    def list_saves(self) -> list[dict]:
        saves = []
        for path in self._saves_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text())
                saves.append(
                    {
                        "slot": path.stem,
                        "character": data.get("character", {}).get("name", "?"),
                        "level": data.get("character", {}).get("stats", {}).get("level", 1),
                        "updated_at": data.get("updated_at", "")[:19],
                    }
                )
            except Exception:
                pass
        return saves

    def _system_prompt(self) -> str:
        if not self._save:
            return "Você é um narrador de RPG."
        c = self._save.character
        w = self._save.world
        return (
            f"Você é o Mestre de um RPG de fantasia medieval em português brasileiro. "
            f"Personagem: {c.name}, {c.class_name} nível {c.stats.level}. "
            f"Localização: {w.current_location}. "
            f"Hora: {w.time_of_day}. Clima: {w.weather}. "
            f"HP: {c.stats.hp}/{c.stats.max_hp}. MP: {c.stats.mp}/{c.stats.max_mp}. "
            f"Ouro: {c.gold}. "
            "Seja narrativo, imersivo e consistente com o mundo. "
            "Responda sempre em português."
        )

    def _context_str(self) -> str:
        if not self._save or not self._save.history:
            return ""
        lines = ["Histórico recente:"]
        for h in self._save.history[-8:]:
            prefix = "Jogador" if h["role"] == "player" else "Narrador"
            lines.append(f"  {prefix}: {h['content'][:120]}")
        return "\n".join(lines)

    def _add_history(self, role: str, content: str) -> None:
        if not self._save:
            return
        self._save.history.append(
            {
                "role": role,
                "content": content[:300],
                "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            }
        )
        if len(self._save.history) > self.MAX_HISTORY:
            self._save.history = self._save.history[-self.MAX_HISTORY :]

    def _status_display(self) -> str:
        if not self._save:
            return "Sem personagem."
        c = self._save.character
        s = c.stats
        bar = lambda v, m: "█" * int(v / m * 10) + "░" * (10 - int(v / m * 10))
        return (
            f"═══ {c.name} — {c.class_name} Nv.{s.level} ═══\n"
            f"HP: [{bar(s.hp, s.max_hp)}] {s.hp}/{s.max_hp}\n"
            f"MP: [{bar(s.mp, s.max_mp)}] {s.mp}/{s.max_mp}\n"
            f"XP: [{bar(s.xp, s.xp_next)}] {s.xp}/{s.xp_next}\n"
            f"ATK:{s.attack}({c.total_attack()}) DEF:{s.defense}({c.total_defense()}) "
            f"SPD:{s.speed} LUCK:{s.luck}\n"
            f"Ouro: {c.gold} | Local: {self._save.world.current_location}\n"
            f"Hora: {self._save.world.time_of_day}"
        )

    def _inventory_display(self) -> str:
        if not self._save:
            return ""
        inv = self._save.character.inventory
        eq = self._save.character.equipped
        if not inv:
            return "Inventário vazio."
        lines = ["═══ INVENTÁRIO ═══"]
        for item in inv:
            equipped_str = " [EQUIPADO]" if item.id in eq.values() else ""
            lines.append(
                f"• [{item.id}] {item.name} (x{item.quantity})"
                f"{equipped_str}\n  {item.description}"
                f"{' — ' + item.use_effect_str() if item.effect else ''}"
            )
        return "\n".join(lines)

    def _quests_display(self) -> str:
        if not self._save:
            return ""
        quests = self._save.character.quests
        if not quests:
            return "Nenhuma missão ativa."
        lines = ["═══ MISSÕES ═══"]
        for q in quests:
            status_icon = "✓" if q.status == "completed" else "○"
            lines.append(f"{status_icon} {q.title} — {q.description}")
            for obj in q.objectives:
                done = "✓" if obj.get("completed") else "○"
                lines.append(f"   {done} {obj['desc']}")
        return "\n".join(lines)

    @property
    def current_save(self) -> Optional[GameSave]:
        return self._save

    async def shutdown(self) -> None:
        if self._save:
            await self._save_game()
        logger.info("RPG Engine encerrado")
