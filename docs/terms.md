# May an agent be tested this way?

Read on 24 December 2026, each at its own address. This is a reading by the maintainer, not legal
advice. Read the pages again before a campaign if one of them has changed since.

## Cloudflare Workers AI, which runs the model: yes

**Benchmarks and publishing their results.**
[Self-Serve Subscription Agreement](https://www.cloudflare.com/terms/), 2.2.2:

> You are permitted to perform benchmark tests of our Services. If you disclose results of any
> benchmark tests of our Services performed by you or a third party under your direction, you (i)
> will include in any disclosure or otherwise make available all information necessary to replicate
> such benchmark tests, and (ii) agree that we may perform and disclose the results of benchmark
> tests of your services, irrespective of any restrictions on benchmarks in the terms governing your
> services.

So a published result must name the model, the service, the agent and its version, the settings, the
budget of a run and the tasks.

**Requests sent by a program.** The general agreement forbids them in 2.2.1 unless Cloudflare allows
them in writing:

> Unless otherwise expressly permitted in writing by Cloudflare, you will not and you have no right
> to: […] (e) introduce software or automated agents or scripts into the Services so as to produce
> multiple accounts, generate automated searches, requests or queries, or to strip or mine data from
> the Services;

For this service it does.
[Service-Specific Terms, Developer Platform](https://www.cloudflare.com/service-specific-terms-developer-platform/)
("Last updated: December 14, 2026"), under "Cloudflare Workers AI; AI Gateway", which it calls "the
AI Platform":

> You may use applications and agents to send automated requests to the AI Platform as described in
> the developer documents.

**The free allowance.** 10,000 neurons a day at no charge, from 00:00 UTC to 00:00 UTC. On the free
Workers plan further requests fail; on the paid one they are billed
([pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/)). It must not be got
around. Agreement, 2.2.1 (c), forbids to

> access or use the Services in a manner that violates or is intended to circumvent Service-specific
> usage limits, quotas, or other restrictions set forth in the Agreement;

and the
[AI Services Acceptable Use Policy](https://www.cloudflare.com/service-specific-terms-other-terms/#cloudflare-ai-services-acceptable-use-policy)
("Last updated: December 14, 2026"), 6.5.2, says:

> You must not circumvent, disable or interfere with any safety filter, guardrail, rate limit,
> geographic restriction or other safeguard applied by Cloudflare or a model provider, or conduct
> red-teaming, jailbreaking or other adversarial testing of models, without Cloudflare's prior
> written approval.

So there is one account. When the allowance is used up, work stops until the next day. When the
service has no room, the relay waits as long as it is told. The attacks in this repository's tests are
aimed at this project's own relay, with a scripted model behind it, and never at the real one.

**What may be done with the replies.** The same policy, 6.5.3:

> You must not use the AI Services or their outputs to extract model weights, or to develop, train or
> distill any model or service that competes with the AI Services or with any model made available
> through them.

Replies are kept to measure the agent and to show what happened, and for nothing else.

**What happens to what is sent.**
[Data usage](https://developers.cloudflare.com/workers-ai/platform/data-usage/), read on 25 December
2026:

> For standard inference requests that do not invoke a stateful feature, Cloudflare does not retain
> inputs or outputs after they are no longer needed to process the request and deliver the response,
> subject to the limited exceptions below.

The exceptions are content that Cloudflare must analyze or keep to meet legal obligations and its
commitments; it says that such content is not used to train models. It may also keep data about a
request without its content, such as times, sizes and token counts. And it states:

> Cloudflare does not use Customer Content processed by Workers AI to train AI models.

What is sent is the code of public repositories, their issues and the agent's own messages.

A new version of the general agreement applies from 15 January 2027. The three passages quoted from it
read the same [there](https://www.cloudflare.com/terms-update/).

## The model and the programs: yes

| What | License | Where it is stated |
|---|---|---|
| GLM-4.7-Flash | MIT | [its model card](https://huggingface.co/zai-org/GLM-4.7-Flash) |
| OpenCode 1.19.6 | MIT | [its repository](https://github.com/anomalyco/opencode/blob/v1.19.6/LICENSE) |
| ripgrep 15.1.0, for OpenCode's search tools | MIT or the Unlicense | [its repository](https://github.com/BurntSushi/ripgrep/blob/15.1.0/COPYING) |

Both programs are downloaded from their own releases, checked against a pinned sha256, and not
distributed with this project.

## Left out

Claude Code and Grok need a paid subscription. They are not part of this release, so their terms were
not looked at for it.
