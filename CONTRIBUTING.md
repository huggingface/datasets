# How to contribute to Datasets?
[![Contributor Covenant](https://img.shields.io/badge/Contributor%20Covenant-2.0-4baaaa.svg)](CODE_OF_CONDUCT.md)

Datasets is an open source project, so all contributions and suggestions are welcome.

You can contribute in many different ways: giving ideas, answering questions, reporting bugs, proposing enhancements,
improving the documentation, fixing bugs,...

Many thanks in advance to every contributor.

In order to facilitate healthy, constructive behavior in an open and inclusive community, we all respect and abide by
our [code of conduct](CODE_OF_CONDUCT.md).

## Contribution rules

We welcome contributions, but maintainer time is the bottleneck in a project as large as Datasets. Please read these
rules before opening an issue or a pull request.

### Open an issue first

If you want to report a bug or suggest a technical improvement, **please open an issue rather than a pull request**.
A well-written issue with concrete details (*what* is wrong or missing, *why* it matters, *how* you'd expect it to
work) is the most helpful thing you can do. It helps us prioritize, design the right solution, and ship a fix quickly.

For every bug-related issue or pull request, **you must state in the description how the bug was discovered**: was it
encountered while using the library in a real-life situation (briefly describe the use case), or found through static
code analysis (for example, reading the code or using an analysis tool)? If a finding from static analysis was later
reproduced, still state that it was originally found through static analysis.

**Issues and pull requests that originate only from a static analysis of the codebase are not welcome.** Reading the
code (or running an AI agent or analysis tool on it) will always surface some theoretical edge cases, but fixing them
adds review and maintenance cost for little benefit to our users. We are much more interested in contributions that
come from a real failure that happened while using the library in a real use case: tell us what you were doing, what
went wrong and how it affected you. Static-analysis findings with no real-world failure behind them will usually be
closed.

In practice, **we prefer to implement most code changes ourselves**. As maintainers we can iterate fast, keep the code
consistent, and ship fixes in a single pass. We will typically pick up issues and open a PR on our side when the timing
is right. This is not about gatekeeping. It is simply how we work most efficiently on a fast-moving codebase, and it
avoids long back-and-forth review cycles that end up being frustrating for everyone.

Pull requests are still welcome for documentation improvements, typo fixes, or changes that have been discussed and
scoped in an issue beforehand. But when in doubt, start with an issue.

### Human-written vs. AI-assisted contributions

You do not need to disclose whether you used AI to help write a contribution, and using AI to help write code is fine.
What matters is that you understand and can explain everything you submit. Submitting AI-generated slop you cannot
explain is not acceptable. You are responsible for the code, tests, and descriptions in your pull request, and you
should be able to answer questions about them during review.

If you use an agent, run it from the `datasets` root directory so it automatically picks up `AGENTS.md`. Your agent
must follow the rules and guidelines defined there. Agent-generated issues and pull requests are held to the same
standards as human-written ones: they need a real use case, a runnable reproducer, and a clear description, and they
must not originate only from static analysis.

We may block accounts that repeatedly open low-quality issues or pull requests.

## How to work on an open Issue?
You have the list of open Issues at: https://github.com/huggingface/datasets/issues

Some of them may have the label `help wanted`: that means that any contributor is welcome to work on them. Issues you
opened yourself can also be worked on once a maintainer has confirmed the approach or labeled them for contributions.

Before you start, make sure the issue is not already assigned to someone else and that nobody has already opened a
pull request for it. You have the assignee (if any) on the top of the right column of the Issue page.

If you would like to work on an issue that is open for contributions:

1. Check for an existing pull request that already addresses it. If one exists, leave suggestions on that PR instead
   of opening a competing one. Only open a competing PR if the existing one is fundamentally flawed or stale (no
   response to review comments and no new commits for two weeks). A PR waiting on maintainer review is not stale.

2. You can self-assign it by commenting on the Issue page with the keyword: `#self-assign`.

3. Work on your self-assigned issue and eventually create a Pull Request.

You don't need to ask "can I work on this?" or "please assign me": those comments add noise. The first pull request
for an eligible issue gets priority.

## How to create a Pull Request?
If you want to add a dataset see specific instructions in the section [*How to add a dataset*](#how-to-add-a-dataset-on-hugging-face).

A pull request should either fix an issue that is open for contributions (link it with a closing keyword such as
`Fixes #123`) or be a standalone PR for a short change with real impact, such as a bug fix or a broken documentation
example. Standalone PRs must include the evidence in the description: for a bug, a short script that fails on `main`
and passes with your fix; for a performance improvement, before and after numbers on a realistic workload. If an issue
already exists for the problem, the PR goes through that issue whether you link it or not. If nobody has reported the
problem yet and the change is not trivial, open an issue first.

Keep the diff minimal: remove unrelated changes and test scripts, and add a regression test for bug fixes. Explain what
you changed and why. Using AI to help write the PR is fine, but you are responsible for understanding and verifying
everything you submit (see [Human-written vs. AI-assisted contributions](#human-written-vs-ai-assisted-contributions)).

1. Fork the [repository](https://github.com/huggingface/datasets) by clicking on the 'Fork' button on the repository's page. This creates a copy of the code under your GitHub user account.

2. Clone your fork to your local disk, and add the base repository as a remote:

    ```bash
    git clone git@github.com:<your Github handle>/datasets.git
    cd datasets
    git remote add upstream https://github.com/huggingface/datasets.git
    ```

3. Create a new branch to hold your development changes:

    ```bash
    git checkout -b a-descriptive-name-for-my-changes
    ```

    **do not** work on the `main` branch.

4. Set up a development environment by running the following command in a virtual environment:

    Simple setup with code formatting only (recommended)
    ```bash
    pip install -e ".[quality]"
    ```
    
    Advanced setup with all the optional dependencies
    ```bash
    pip install -e ".[dev]"
    ```

   (If datasets was already installed in the virtual environment, remove
   it with `pip uninstall datasets` before reinstalling it in editable
   mode with the `-e` flag.)

5. Develop the features on your branch.

6. Format your code. Run `black` and `ruff` so that your newly added files look nice with the following command:

    ```bash
    make style
    ```
   
7. _(Optional)_ You can also use [`pre-commit`](https://pre-commit.com/) to format your code automatically each time run `git commit`, instead of running `make style` manually. 
To do this, install `pre-commit` via `pip install pre-commit` and then run `pre-commit install` in the project's root directory to set up the hooks.
Note that if any files were formatted by `pre-commit` hooks during committing, you have to run `git commit` again .


8. Once you're happy with your contribution, add your changed files and make a commit to record your changes locally:

    ```bash
    git add -u
    git commit
    ```

    It is a good idea to sync your copy of the code with the original
    repository regularly. This way you can quickly account for changes:

    ```bash
    git fetch upstream
    git rebase upstream/main
    ```

9. Once you are satisfied, push the changes to your fork repo using:

   ```bash
   git push -u origin a-descriptive-name-for-my-changes
   ```

   Go the webpage of your fork on GitHub. Click on "Pull request" to send your changes to the project maintainers for review.

## Reviewing other people's PRs

Reviews from the community are welcome when they tell us something new, but maintainers read every comment on a PR.
Before commenting on a PR you didn't open, make sure you have something specific to say:

- If you found a problem or have a concrete change to propose, leave an inline comment on the relevant lines, ideally
  as a GitHub suggestion the author can apply directly. A reproducer helps if you're reporting a bug.
- If you reported the issue the PR fixes, a quick note saying whether it fixes your case is useful.
- Please don't post general summaries or "I tested this and it works" reports. Approvals from non-maintainers don't
  affect whether a PR gets merged, and a long comment that restates the PR costs us time without changing the outcome.

## Datasets on Hugging Face

### How to add a dataset on Hugging Face

You can share your dataset on https://huggingface.co/datasets directly using your account (no need to open a PR on GitHub), see the documentation:

* [Create a dataset and upload files on the website](https://huggingface.co/docs/datasets/upload_dataset)
* [Advanced guide using the CLI](https://huggingface.co/docs/datasets/share)

### How to contribute to the dataset cards

Improving the documentation of datasets is an ever-increasing effort, and we invite users to contribute by sharing their insights with the community in the `README.md` dataset cards provided for each dataset.

If you see that a dataset card is missing information that you are in a position to provide (as an author of the dataset or as an experienced user), the best thing you can do is to open a Pull Request on the Hugging Face Hub. To do, go to the "Files and versions" tab of the dataset page and edit the `README.md` file. We provide:

* a [template](https://github.com/huggingface/datasets/blob/main/templates/README.md)
* a [guide](https://github.com/huggingface/datasets/blob/main/templates/README_guide.md) describing what information should go into each of the paragraphs
* and if you need inspiration, we recommend looking through a [completed example](https://huggingface.co/datasets/eli5/blob/main/README.md)

If you are a **dataset author**... you know what to do, it is your dataset after all ;) ! We would especially appreciate if you could help us fill in information about the process of creating the dataset, and take a moment to reflect on its social impact and possible limitations if you haven't already done so in the dataset paper or in another data statement.

If you are a **user of a dataset**, the main source of information should be the dataset paper if it is available: we recommend pulling information from there into the relevant paragraphs of the template. We also eagerly welcome discussions on the [Considerations for Using the Data](https://github.com/huggingface/datasets/blob/main/templates/README_guide.md#considerations-for-using-the-data) based on existing scholarship or personal experience that would benefit the whole community.

Finally, if you want more information on the how and why of dataset cards, we strongly recommend reading the foundational works [Datasheets for Datasets](https://huggingface.co/papers/1803.09010) and [Data Statements for NLP](https://www.aclweb.org/anthology/Q18-1041/).

Thank you for your contribution!

## Code of conduct

This project adheres to the HuggingFace [code of conduct](CODE_OF_CONDUCT.md).
By participating, you are expected to abide by this code.
