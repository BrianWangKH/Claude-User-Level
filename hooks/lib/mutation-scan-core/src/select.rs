//! The mutants that run: qg_mutate.select (lines 87-101). Lines are taken round-robin, ordered by their best priority,
//! and each line gives its highest-priority mutant first, so a cap of N spreads over N lines before a second mutant
//! of any line is taken.

use crate::mutant::Mutant;
use std::collections::BTreeMap;

pub fn select(mutants: Vec<Mutant>, limit: usize) -> Vec<Mutant> {
    let mut groups: Vec<Vec<Mutant>> = Vec::new();
    let mut group_of: BTreeMap<(String, usize), usize> = BTreeMap::new();
    for mutant in mutants {
        let key = (mutant.file.clone(), mutant.line);
        match group_of.get(&key) {
            Some(&index) => groups[index].push(mutant),
            None => {
                group_of.insert(key, groups.len());
                groups.push(vec![mutant]);
            }
        }
    }
    for group in &mut groups {
        group.sort_by_key(|m| m.priority);
    }
    groups.sort_by_key(|group| {
        let first = &group[0];
        (group.iter().map(|m| m.priority).min(), first.file.clone(), first.line)
    });
    let mut chosen = Vec::new();
    let mut round = 0;
    while chosen.len() < limit && groups.iter().any(|group| round < group.len()) {
        for group in &groups {
            if round < group.len() && chosen.len() < limit {
                chosen.push(group[round].clone());
            }
        }
        round += 1;
    }
    chosen
}
