//! The seccomp denylist of the gate sandbox: a classic BPF program that allows every syscall except a configured list,
//! which bwrap loads with `--seccomp FD`. The program is built here as bytes (no seccomp crate): `program` is a pure
//! function of an architecture and the rules, `rules` maps config names through the `x86_64` table below (data, not logic).
//! The bytes go to an unlinked file (`write_program_file`), whose descriptor is passed to bwrap (`with_seccomp_argv`).

use serde_json::{Map, Value};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Seek, SeekFrom, Write};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

/// `AUDIT_ARCH_X86_64` (`EM_X86_64` with the 64-bit and little-endian flags): the only architecture the filter allows.
pub const AUDIT_ARCH_X86_64: u32 = 0xC000_003E;
/// The x32 flag of a syscall number on `x86_64` (`__X32_SYSCALL_BIT`): such a call is killed, not matched by name.
const X32_SYSCALL_BIT: u32 = 0x4000_0000;
/// The one name that returns ENOSYS instead of EPERM: its flags sit behind a pointer a filter cannot read, so glibc
/// falls back to clone when clone3 reports ENOSYS.
const ENOSYS_NAME: &str = "clone3";

/// `SECCOMP_RET_KILL_PROCESS`, `SECCOMP_RET_ALLOW`, `SECCOMP_RET_ERRNO` (linux/seccomp.h).
const RET_KILL_PROCESS: u32 = 0x8000_0000;
const RET_ALLOW: u32 = 0x7fff_0000;
const RET_ERRNO: u32 = 0x0005_0000;
/// errno values of the two denial returns (asm-generic/errno-base.h, errno.h).
const EPERM: u32 = 1;
const ENOSYS: u32 = 38;

/// The kernel's limit on a classic BPF program (`BPF_MAXINSNS`).
pub const MAX_INSNS: usize = 4096;

/// Classic BPF opcodes (linux/filter.h): `BPF_LD|BPF_W|BPF_ABS`, `BPF_JMP|BPF_JEQ|BPF_K`, `BPF_JMP|BPF_JSET|BPF_K`,
/// `BPF_RET|BPF_K`.
const LD_W_ABS: u16 = 0x20;
const JEQ_K: u16 = 0x15;
const JSET_K: u16 = 0x45;
const RET_K: u16 = 0x06;
/// Offsets in struct `seccomp_data`: the syscall number, then the architecture.
const OFFSET_NR: u32 = 0;
const OFFSET_ARCH: u32 = 4;

/// `x86_64` syscall numbers (the kernel's `unistd_64.h`): every name the config may deny.
pub const X86_64_SYSCALLS: &[(&str, u32)] = &[
    ("mount", 165),
    ("umount2", 166),
    ("pivot_root", 155),
    ("chroot", 161),
    ("ptrace", 101),
    ("process_vm_readv", 310),
    ("process_vm_writev", 311),
    ("kexec_load", 246),
    ("kexec_file_load", 320),
    ("init_module", 175),
    ("finit_module", 313),
    ("delete_module", 176),
    ("bpf", 321),
    ("perf_event_open", 298),
    ("userfaultfd", 323),
    ("reboot", 169),
    ("swapon", 167),
    ("swapoff", 168),
    ("acct", 163),
    ("add_key", 248),
    ("request_key", 249),
    ("keyctl", 250),
    ("unshare", 272),
    ("setns", 308),
    ("open_by_handle_at", 304),
    ("name_to_handle_at", 303),
    ("pidfd_getfd", 438),
    ("fsopen", 430),
    ("fsconfig", 431),
    ("fsmount", 432),
    ("fspick", 433),
    ("move_mount", 429),
    ("open_tree", 428),
    ("mount_setattr", 442),
    ("personality", 135),
    ("clone3", 435),
];

/// One denied syscall: its `x86_64` number and the value its rule returns.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Rule {
    pub nr: u32,
    pub ret: u32,
}

/// The `x86_64` number of a syscall name, or None when the table has no such name.
#[must_use]
pub fn x86_64_number(name: &str) -> Option<u32> {
    X86_64_SYSCALLS.iter().find(|(known, _)| *known == name).map(|(_, nr)| *nr)
}

/// The rules for the configured names: each name through the table; clone3 returns ENOSYS, every other name EPERM. An
/// unknown name is an error (the gate fails closed, nothing is skipped). A name repeated keeps its first rule.
///
/// # Errors
///
/// Returns an error naming the name when it is not an `x86_64` syscall in the table.
pub fn rules(names: &[String]) -> Result<Vec<Rule>, String> {
    let mut out: Vec<Rule> = Vec::new();
    for name in names {
        let nr = x86_64_number(name)
            .ok_or_else(|| format!("gate_sandbox.seccomp_denied_syscalls: {name:?} is not an x86_64 syscall name"))?;
        if out.iter().any(|rule| rule.nr == nr) {
            continue;
        }
        let errno = if name == ENOSYS_NAME { ENOSYS } else { EPERM };
        out.push(Rule { nr, ret: RET_ERRNO | errno });
    }
    Ok(out)
}

/// The denied names of a `gate_sandbox` section (its `seccomp_denied_syscalls` list of strings).
///
/// # Errors
///
/// Returns an error when the section has no `seccomp_denied_syscalls` list, or any item of it is not a string.
pub fn denied_names(section: &Map<String, Value>) -> Result<Vec<String>, String> {
    section
        .get("seccomp_denied_syscalls")
        .and_then(Value::as_array)
        .and_then(|items| items.iter().map(|v| v.as_str().map(str::to_string)).collect())
        .ok_or_else(|| "gate_sandbox.seccomp_denied_syscalls must be a list of strings".to_string())
}

/// The filter for `x86_64` with the configured names denied: `program(AUDIT_ARCH_X86_64, &rules(names)?)`.
///
/// # Errors
///
/// Returns the errors of [`rules`] and of [`program`].
pub fn filter(names: &[String]) -> Result<Vec<u8>, String> {
    program(AUDIT_ARCH_X86_64, &rules(names)?)
}

#[derive(Clone, Copy, Debug)]
struct Insn {
    code: u16,
    jt: u8,
    jf: u8,
    k: u32,
}

fn load(offset: u32) -> Insn {
    Insn { code: LD_W_ABS, jt: 0, jf: 0, k: offset }
}

fn ret(value: u32) -> Insn {
    Insn { code: RET_K, jt: 0, jf: 0, k: value }
}

/// The classic BPF program for `arch`: a foreign architecture is killed; an x32 call is killed; each rule's number
/// returns its value; every other syscall is allowed. Layout (jumps are relative to the next instruction):
///   0 load arch; 1 if arch == `AUDIT_ARCH_X86_64` skip the kill; 2 kill; 3 load nr; 4 if nr has the x32 bit fall to 5,
///   else skip 5; 5 kill; then per rule: JEQ nr (match falls to its RET, else skips it), RET value; last RET ALLOW.
/// Returns the 8-byte `sock_filter` records, little endian.
///
/// # Errors
///
/// Returns an error when the program would need more than `MAX_INSNS` instructions, the kernel's limit.
pub fn program(arch: u32, rules: &[Rule]) -> Result<Vec<u8>, String> {
    let mut insns = vec![
        load(OFFSET_ARCH),
        Insn { code: JEQ_K, jt: 1, jf: 0, k: arch },
        ret(RET_KILL_PROCESS),
        load(OFFSET_NR),
        Insn { code: JSET_K, jt: 0, jf: 1, k: X32_SYSCALL_BIT },
        ret(RET_KILL_PROCESS),
    ];
    for rule in rules {
        insns.push(Insn { code: JEQ_K, jt: 0, jf: 1, k: rule.nr });
        insns.push(ret(rule.ret));
    }
    insns.push(ret(RET_ALLOW));
    if insns.len() > MAX_INSNS {
        return Err(format!("seccomp program needs {} instructions, the kernel allows {MAX_INSNS}", insns.len()));
    }
    let mut bytes = Vec::with_capacity(insns.len() * 8);
    for insn in &insns {
        bytes.extend_from_slice(&insn.code.to_le_bytes());
        bytes.push(insn.jt);
        bytes.push(insn.jf);
        bytes.extend_from_slice(&insn.k.to_le_bytes());
    }
    Ok(bytes)
}

static FILE_COUNT: AtomicU64 = AtomicU64::new(0);

/// The program in an unlinked file under `dir`, rewound to its start: the descriptor is what bwrap's --seccomp reads.
/// The name exists only while the bytes are written, so no file is left behind; the caller closes the descriptor.
///
/// # Errors
///
/// Returns an `io::Error` when the file can't be created, written, rewound or unlinked.
pub fn write_program_file(dir: &Path, program: &[u8]) -> io::Result<File> {
    let n = FILE_COUNT.fetch_add(1, Ordering::Relaxed);
    let path = dir.join(format!("seccomp-{}-{n}.bpf", std::process::id()));
    let mut file = OpenOptions::new().read(true).write(true).create_new(true).open(&path)?;
    let written = file.write_all(program).and_then(|()| file.seek(SeekFrom::Start(0)).map(drop));
    let unlinked = fs::remove_file(&path);
    written.and(unlinked).map(|()| file)
}

/// bwrap's argv with `--seccomp FD` after bwrap's path (bwrap's options come before `--`, so the position is free).
#[must_use]
pub fn with_seccomp_argv(mut argv: Vec<String>, fd: i32) -> Vec<String> {
    let at = argv.len().min(1);
    argv.splice(at..at, ["--seccomp".to_string(), fd.to_string()]);
    argv
}
