//! Generates this repository's own workflows.
//!
//! Every job runs on the GitHub-hosted runner each workflow builder sets by
//! default (`ubuntu-latest`).

use gh_workflow_tailcall::generate::Generate;
use gh_workflow_tailcall::toolchain::Toolchain;
use gh_workflow_tailcall::*;

/// The branch these workflows release from.
const BRANCH: &str = "main";

#[test]
fn generate() {
    let standard = StandardWorkflow::default().auto_fix(true).to_owned();
    let ci = standard
        .to_ci_workflow()
        .add_job("release-dry-run", release_dry_run_job())
        .add_job("release", release_job());
    Generate::new(ci).name("ci.yml").generate().unwrap();
    Generate::new(standard.to_autofix_workflow())
        .name("autofix.yml")
        .generate()
        .unwrap();
}

/// Labels pull requests. Drafting and publishing releases is the `release`
/// job's work, so the drafter itself no longer runs.
#[test]
fn generate_labeler() {
    let labeler = Step::new("Auto Labeler")
        .uses("release-drafter", "release-drafter/autolabeler", "v7")
        .add_env(("GITHUB_TOKEN", "${{ secrets.GITHUB_TOKEN }}"))
        .add_with(("config-name", "release-drafter.yml"));
    let mut workflow = release_drafter_workflow();
    if let Some(event) = workflow.on.as_mut() {
        event.push = None;
    }
    workflow.jobs = None;
    Generate::new(workflow.add_job("label", Job::new("label").add_step(labeler)))
        .name("release-drafter.yml")
        .generate()
        .unwrap();
}

/// Shows on a pull request which crates and versions a merge would publish.
/// It has no registry token and cannot write to the repository.
fn release_dry_run_job() -> Job {
    release_steps(
        Job::new("Release Dry Run")
            .cond(Expression::new("github.event_name == 'pull_request'"))
            .permissions(
                Permissions::default()
                    .contents(Level::Read)
                    .pull_requests(Level::Read),
            ),
    )
}

/// Releases every push to the branch once the other jobs have passed. The rules
/// live in `.github/scripts/release.py`.
fn release_job() -> Job {
    let job = Job::new("Release")
        .add_needs("build")
        .add_needs("lint")
        .cond(Expression::new(format!(
            "github.event_name == 'push' && github.ref == 'refs/heads/{BRANCH}' && \
             github.repository == 'tailcallhq/gh-workflow'"
        )))
        .permissions(
            Permissions::default()
                .contents(Level::Write)
                .pull_requests(Level::Read),
        )
        // One release at a time, and never stop one halfway.
        .concurrency(
            Concurrency::new(Expression::new("release-${{ github.ref }}"))
                .cancel_in_progress(false),
        );
    release_steps(job).add_step(
        Step::new("Publish Release")
            .run("python3 .github/scripts/release.py publish")
            .add_env(("GH_TOKEN", "${{ secrets.GITHUB_TOKEN }}"))
            .add_env((
                "CARGO_REGISTRY_TOKEN",
                "${{ secrets.CARGO_REGISTRY_TOKEN }}",
            )),
    )
}

/// The steps both release jobs share. None of them publishes anything.
fn release_steps(job: Job) -> Job {
    // The plan needs every commit and tag since the last release.
    job.add_step(Step::checkout().add_with(("fetch-depth", 0)))
        .add_step(Toolchain::default().add_stable())
        .add_step(
            Step::new("Test Release Script")
                .run("python3 -m unittest discover -s .github/scripts -p 'test_*.py'"),
        )
        .add_step(
            Step::new("Plan Release")
                .run("python3 .github/scripts/release.py plan")
                .add_env(("GH_TOKEN", "${{ secrets.GITHUB_TOKEN }}")),
        )
        .add_step(Step::new("Check Crates").run("python3 .github/scripts/release.py check"))
}
