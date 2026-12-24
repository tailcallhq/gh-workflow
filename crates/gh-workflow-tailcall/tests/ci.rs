//! Generates this repository's own workflows.
//!
//! Every job runs on the GitHub-hosted runner each workflow builder sets by
//! default (`ubuntu-latest`).

use gh_workflow_tailcall::generate::Generate;
use gh_workflow_tailcall::*;

/// release-drafter v7.11.0
const RELEASE_DRAFTER: &str = "d1a19e60e81a7e650d00a7de9277f87e439117ea";
/// setup-rust-toolchain v1
const SETUP_RUST: &str = "166cdcfd11aee3cb47222f9ddb555ce30ddb9659";

#[test]
fn generate() {
    let standard = StandardWorkflow::default().auto_fix(true).to_owned();
    // Pushes to `main` run one at a time and in order, so an older commit can
    // never be released after a newer one. Pull requests do not wait.
    let ci = standard
        .to_ci_workflow()
        .concurrency(Concurrency::new(Expression::new(
            "ci-${{ github.event_name == 'push' && github.ref || github.run_id }}",
        )))
        .add_job("release", release_job())
        .add_job("release-dry-run", dry_run_job());
    Generate::new(ci).name("ci.yml").generate().unwrap();
    Generate::new(standard.to_autofix_workflow())
        .name("autofix.yml")
        .generate()
        .unwrap();
}

/// Releases every push to `main` once the other jobs have passed.
fn release_job() -> Job {
    Job::new("Release")
        .add_needs("build")
        .add_needs("lint")
        .cond(Expression::new(
            "github.event_name == 'push' && github.ref == 'refs/heads/main' && \
             github.repository == 'tailcallhq/gh-workflow'",
        ))
        .permissions(
            Permissions::default()
                .contents(Level::Write)
                .pull_requests(Level::Read),
        )
        .add_step(Step::checkout())
        .add_step(
            Step::new("Setup Rust Toolchain")
                .uses("actions-rust-lang", "setup-rust-toolchain", SETUP_RUST)
                .add_with(("toolchain", "stable")),
        )
        .add_step(Step::new("Install cargo-edit").run("cargo install cargo-edit --locked"))
        .add_step(
            Step::new("Publish GitHub Release")
                .uses("release-drafter", "release-drafter", RELEASE_DRAFTER)
                .id("release")
                .add_with(("commitish", "${{ github.sha }}"))
                .add_with(("publish", true)),
        )
        .add_step(
            Step::new("Publish to Crates.io")
                .run("cargo set-version --workspace \"$VERSION\"\ncargo publish --workspace --allow-dirty")
                .add_env(("VERSION", "${{ steps.release.outputs.resolved_version }}"))
                .add_env((
                    "CARGO_REGISTRY_TOKEN",
                    "${{ secrets.CARGO_REGISTRY_TOKEN }}",
                )),
        )
}

/// TEMPORARY: evidence for the pull request, removed before review.
fn dry_run_job() -> Job {
    Job::new("Release Dry Run")
        .cond(Expression::new(
            "github.event_name == 'pull_request'",
        ))
        .permissions(
            Permissions::default()
                .contents(Level::Read)
                .pull_requests(Level::Read),
        )
        .add_step(Step::checkout())
        .add_step(
            Step::new("Setup Rust Toolchain")
                .uses("actions-rust-lang", "setup-rust-toolchain", SETUP_RUST)
                .add_with(("toolchain", "stable")),
        )
        .add_step(Step::new("Install cargo-edit").run("cargo install cargo-edit --locked"))
        .add_step(
            Step::new("Publish GitHub Release")
                .uses("release-drafter", "release-drafter", RELEASE_DRAFTER)
                .id("release")
                .add_with(("commitish", "${{ github.sha }}"))
                .add_with(("dry-run", true)),
        )
        .add_step(
            Step::new("Publish to Crates.io")
                .run("cargo set-version --workspace \"$VERSION\"\ncargo publish --workspace --allow-dirty --dry-run")
                .add_env(("VERSION", "${{ steps.release.outputs.resolved_version }}")),
        )
}

/// Labels pull requests; the labels pick the version and the release notes.
#[test]
fn generate_labeler() {
    let event = PullRequestTarget::default()
        .add_type(PullRequestType::Opened)
        .add_type(PullRequestType::Reopened)
        .add_type(PullRequestType::Synchronize)
        .add_type(PullRequestType::Edited)
        .add_branch("main");
    let labeler = Workflow::new("Release Drafter")
        .on(Event::default().pull_request_target(event))
        .permissions(
            Permissions::default()
                .contents(Level::Read)
                .pull_requests(Level::Write),
        )
        .add_job(
            "label",
            Job::new("label").add_step(Step::new("Auto Labeler").uses(
                "release-drafter",
                "release-drafter/autolabeler",
                RELEASE_DRAFTER,
            )),
        );
    Generate::new(labeler)
        .name("release-drafter.yml")
        .generate()
        .unwrap();
}
