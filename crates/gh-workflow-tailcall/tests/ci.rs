//! Generates this repository's own workflows.
//!
//! Every job runs on the GitHub-hosted runner each workflow builder sets by
//! default (`ubuntu-latest`).

use gh_workflow_tailcall::generate::Generate;
use gh_workflow_tailcall::{release_drafter_workflow, release_publish_workflow, StandardWorkflow};

#[test]
fn generate() {
    let standard = StandardWorkflow::default().auto_fix(true).to_owned();
    Generate::new(standard.to_ci_workflow())
        .name("ci.yml")
        .generate()
        .unwrap();
    Generate::new(standard.to_autofix_workflow())
        .name("autofix.yml")
        .generate()
        .unwrap();
}

#[test]
fn generate_release_workflows() {
    Generate::new(release_drafter_workflow())
        .name("release-drafter.yml")
        .generate()
        .unwrap();
    Generate::new(release_publish_workflow())
        .name("release.yml")
        .generate()
        .unwrap();
}
