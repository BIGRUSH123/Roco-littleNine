//! skills — 技能 JSON（data/skills/*.json）→ 强类型结构。
//! 字段与 backend/sim/skill.py::Skill.load 对齐。

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(from = "SkillJsonRaw")]
pub struct SkillJson {
    pub id: i64,
    pub name: String,
    pub element: String,
    pub skill_type: String,
    pub power: i64,
    pub energy_cost: i64,
    pub counter: String,
    pub priority: i64,
    /// 连击数：-1=不参与连击（JSON 显式写），1=单次，2+=多次。
    /// 缺省 1=单次，与 py SimFactory._build_skill_list 一致（Skill.load
    /// 曾缺省 -1 造成双加载器不一致，已统一为 1）。
    pub combo: i64,
    pub combo_keyword: Option<bool>,
    pub effects: Vec<serde_json::Value>,
    pub exclusive_to: String,
    pub transmission: i64,
    pub description: String,
    pub usable_while_charging: bool,
    pub use_devotion: bool,
    pub choices: Vec<serde_json::Value>,
    pub morph: Option<serde_json::Value>,
    pub qiaobian: Option<serde_json::Value>,
    pub tag: String,
}

#[derive(Deserialize)]
struct SkillJsonRaw {
    #[serde(default)]
    id: i64,
    name: String,
    #[serde(default)]
    element: String,
    #[serde(default)]
    skill_type: String,
    #[serde(default)]
    power: i64,
    #[serde(default)]
    energy_cost: i64,
    #[serde(default)]
    counter: String,
    #[serde(default)]
    priority: i64,
    #[serde(default)]
    combo: Option<i64>,
    #[serde(default)]
    combo_keyword: Option<bool>,
    #[serde(default)]
    effects: Vec<serde_json::Value>,
    #[serde(default)]
    exclusive_to: String,
    #[serde(default)]
    transmission: i64,
    #[serde(default)]
    description: String,
    #[serde(default)]
    usable_while_charging: bool,
    #[serde(default)]
    use_devotion: bool,
    #[serde(default)]
    choices: Vec<serde_json::Value>,
    #[serde(default)]
    morph: Option<serde_json::Value>,
    #[serde(default)]
    qiaobian: Option<serde_json::Value>,
    #[serde(default)]
    tag: String,
}

impl From<SkillJsonRaw> for SkillJson {
    fn from(r: SkillJsonRaw) -> Self {
        let has_combo_key = r.combo.is_some();
        Self {
            id: r.id,
            name: r.name,
            element: r.element,
            skill_type: r.skill_type,
            power: r.power,
            energy_cost: r.energy_cost,
            counter: r.counter,
            priority: r.priority,
            combo: r.combo.unwrap_or(1),
            combo_keyword: r.combo_keyword.or(Some(has_combo_key)),
            effects: r.effects,
            exclusive_to: r.exclusive_to,
            transmission: r.transmission,
            description: r.description,
            usable_while_charging: r.usable_while_charging,
            use_devotion: r.use_devotion,
            choices: r.choices,
            morph: r.morph,
            qiaobian: r.qiaobian,
            tag: r.tag,
        }
    }
}

/// 从项目 data/skills 目录加载全部技能（文件名 = 技能名）。
pub fn load_skill_dir(dir: &std::path::Path) -> std::io::Result<Vec<SkillJson>> {    let mut out = Vec::new();
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) == Some("json") {
            if path.file_name().and_then(|n| n.to_str()) == Some("_ids.json") {
                continue;
            }
            let text = std::fs::read_to_string(&path)?;
            match serde_json::from_str::<SkillJson>(&text) {
                Ok(skill) => out.push(skill),
                Err(e) => eprintln!("skip {}: {e}", path.display()),
            }
        }
    }
    Ok(out)
}

/// 全局技能缓存（按技能名索引，惰性加载一次）。
pub fn all_skills() -> &'static std::collections::BTreeMap<String, SkillJson> {
    static CACHE: std::sync::OnceLock<std::collections::BTreeMap<String, SkillJson>> =
        std::sync::OnceLock::new();
    CACHE.get_or_init(|| {
        let mut m = std::collections::BTreeMap::new();
        if let Ok(list) = load_skill_dir(std::path::Path::new("data/skills")) {
            for s in list {
                m.insert(s.name.clone(), s);
            }
        }
        m
    })
}

/// 按名查技能（形态变换 build_skills / 借用等按名构建场景）。
/// 相对 CWD 的 data/skills 惰性加载一次（与 VmEngine::new("data") 同约定）。
pub fn skill_by_name(name: &str) -> Option<SkillJson> {
    all_skills().get(name).cloned()
}

/// 按 ID 查技能名（愿力血脉技能查表）。
pub fn skill_by_id(id: i64) -> Option<SkillJson> {
    all_skills().values().find(|s| s.id == id).cloned()
}

/// 按名批量构建 BattleSkill（py battle.build_skills）。
pub fn build_skills(names: &[String]) -> Vec<crate::battle_state::BattleSkill> {
    names
        .iter()
        .filter_map(|n| skill_by_name(n))
        .map(crate::battle_state::BattleSkill::from_base)
        .collect()
}
