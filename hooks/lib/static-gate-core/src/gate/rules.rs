//! Running the rules over an evaluation: the shape rules (CCN, WMC), the duplicate rule and its markers.

use super::*;

pub(crate) fn evaluate_rules(e: &mut Evaluation, deadline: Option<Instant>) -> Result<GateRun> {
    let mut run = GateRun {
        findings: Vec::new(),
        wmc: BTreeMap::new(),
        class_wmc: BTreeMap::new(),
        limits: e.limits.clone(),
        unmeasured: e.unmeasured.clone(),
        unmeasured_ccn: None,
        files: Vec::new(),
    };
    unmeasured_ccn(&mut run)?;
    let mut tick = || {
        if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
            Err(RuleError::Deadline)
        } else {
            Ok(())
        }
    };
    let mut shapes = StaticFindings::default();
    let shape_texts = RefCell::new(BTreeMap::<String, String>::new());
    let shape_bases = RefCell::new(BTreeMap::<String, Option<String>>::new());
    let empty_texts = BTreeMap::new();
    let empty_bases = BTreeMap::new();
    {
        let ctx = RuleContext {
            changes: &e.changes,
            change_order: &e.change_order,
            texts: &empty_texts,
            langs: &e.langs,
            limits: &e.limits,
            base_texts: &empty_bases,
            language_limits: None,
            language_notes: None,
        };
        let mut read_text = |path: &str| -> std::result::Result<String, String> {
            let bytes = fs::read(e.root.join(path)).map_err(|error| error.to_string())?;
            let text = String::from_utf8_lossy(&bytes).into_owned();
            shape_texts
                .borrow_mut()
                .insert(path.to_owned(), text.clone());
            Ok(text)
        };
        let mut read_base = |path: &str| -> std::result::Result<Option<String>, String> {
            let text = git_show(&e.root, &e.base, path).map_err(|error| error.to_string())?;
            shape_bases
                .borrow_mut()
                .insert(path.to_owned(), text.clone());
            Ok(text)
        };
        if let Err(error) = evaluate_shapes_with_reader(
            &ctx,
            &mut shapes,
            &mut read_text,
            &mut read_base,
            &mut tick,
        ) {
            match error {
                RuleError::Deadline => return Err(Error::RunCut),
                other => return Err(rule_error(other)),
            }
        }
    }
    e.texts = shape_texts.into_inner();
    e.base_texts = shape_bases.into_inner();
    copy_shapes(&mut run, shapes);
    let corpus = match load_corpus(
        &e.root,
        &e.changes,
        &e.langs,
        &e.excludes,
        &e.texts,
        deadline,
    ) {
        Ok(corpus) => corpus,
        Err(Error::Deadline) => return Err(Error::RunCut),
        Err(error) => return Err(error),
    };
    let ctx = RuleContext {
        changes: &e.changes,
        change_order: &e.change_order,
        texts: &e.texts,
        langs: &e.langs,
        limits: &e.limits,
        base_texts: &e.base_texts,
        language_limits: None,
        language_notes: None,
    };
    let duplicated = match evaluate_duplicates(&ctx, &corpus, &mut tick) {
        Ok(found) => found,
        Err(RuleError::Deadline) => return Err(Error::RunCut),
        Err(error) => return Err(rule_error(error)),
    };
    run.findings.extend(duplicated);
    Ok(run)
}

pub(crate) fn copy_shapes(run: &mut GateRun, shapes: StaticFindings) {
    run.findings.extend(shapes.findings);
    run.files = shapes.files;
    run.wmc = shapes.wmc;
    run.class_wmc = shapes
        .class_wmc
        .into_iter()
        .map(|(path, classes)| (path, json!(classes)))
        .collect();
}

/// The CCN limit of an unmeasured language is the plain `ccn_max`; CRAP is not measured there.
pub(crate) fn unmeasured_ccn(run: &mut GateRun) -> Result<()> {
    if run.unmeasured.is_empty() {
        return Ok(());
    }
    run.unmeasured_ccn = Some(number(&run.limits, "ccn_max")?);
    Ok(())
}
