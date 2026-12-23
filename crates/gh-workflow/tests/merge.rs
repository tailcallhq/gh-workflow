use gh_workflow::*;
use merge::Merge;
use pretty_assertions::assert_eq;

#[test]
fn event_merge_keeps_set_fields_and_fills_unset_ones() {
    let mut actual = Event::default().fork(true);
    actual.merge(Event::default().fork(false).public(true));

    let expected = Event::default().fork(true).public(true);
    assert_eq!(actual, expected);
}

#[test]
fn step_value_merge_keeps_set_fields_and_fills_unset_ones() {
    let mut actual = StepValue::run("first").name("kept");
    actual.merge(StepValue::run("second").name("dropped").shell("bash"));

    let expected = StepValue::run("first").name("kept").shell("bash");
    assert_eq!(actual, expected);
}
