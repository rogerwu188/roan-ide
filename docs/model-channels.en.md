# Configure model channels

As an admin, open Model access (`/admin#model-access`). Add and test a channel, then enable Claude, GPT, or Gemini. All three start disabled. Give each channel a distinct name. Usage records keep the name in effect at request time.

## Model sources and defaults

API channels and Subscription accounts list the models enabled for each source. Expand Add model to search for other models. For subscriptions, you can also enter a model ID. Enabling or disabling a model applies to all its sources across the site. Expand Accounts to see quotas and reset times by terminal. If a sign-in expires, select Sign in again.

Under Defaults, select the default and fallback models. For GPT, set the default and allowed reasoning effort levels. Select Save at the bottom to apply changes across model types or Discard to restore the last saved settings. Use Edit on a channel to save its status, service types, mappings, and quota separately.

For admins, `GET /v1/settings/model-policy` includes `channel_ids` for each model, listing the channels that offer it. `subscription` indicates whether a subscription offers it. `sources` retains the list of names. See Model policy for permissions and routing.

## AWS Bedrock

1. Under API channels, select Add channel. Choose AWS Bedrock as the type. Use AWS Bedrock or a name that includes the region.
2. Enter the AWS region code, such as `us-east-1`. The service builds the endpoint from the region.
3. Next to Bedrock API Key, follow the AWS Bedrock link to the [AWS console](https://console.aws.amazon.com/bedrock/home#/api-keys). Check the region and permissions. Follow the [AWS instructions](https://docs.aws.amazon.com/bedrock/latest/userguide/api-keys-generate.html) to generate a key. Paste it into Bedrock API Key. Do not enter an AWS access key ID or secret access key.
4. Select Test connection. Once connected, expand Models and check the target model. The test reads the regional catalog. Inference requires separate permission for the model. Availability varies by region and account.
5. Follow Save and enable below. Configure model mappings first if the worker uses a different name from the Bedrock model ID.

## TeamRelay

1. In Model access, select Add channel. Choose TeamRelay or another gateway as the type and enter TeamRelay as the name.
2. Enter `https://relay.example.com` as the gateway URL without a generation path. For other gateways, use the service URL from the provider. See [TeamRelay setup](https://docs.relay.example.com/en/docs/faq/access).
3. Follow the TeamRelay link next to Key. Get a key from the provider and paste it into Key.
4. Select Test connection. Once connected, expand Models. Claude requires Messages, GPT requires Responses, and Gemini requires Chat Completions. After selecting GPT, test again to run a real command. The model appears as available only after the command succeeds. If the gateway has no model list, enter names manually. Check the key's [protocols](https://docs.relay.example.com/en/docs/protocols) and models.
5. Follow Save and enable below.

## GPT endpoints on Azure OpenAI and gateways

Use these steps for Azure OpenAI, Azure API Management, and gateways such as TeamRelay or New API. The service detects the format. This channel supports GPT models only and requires the Responses endpoint.

1. Select Add channel and choose GPT endpoint (Azure or gateway).
2. Paste the URL and key from the provider. The URL can include or omit `/v1`, `/openai`, `/openai/v1`, `/responses`, and `api-version`.
3. Under Models, enter the provider name on the left (the deployment name for Azure). Choose the corresponding local model on the right if the family is unknown. Each pair identifies one model. Only mapped models can use the channel.
4. Set the rate multiplier. The default is 1.00 and the range is 0.10 to 5.00. Azure Data Zone sets it to 1.10. Enter any gateway adjustment. The multiplier applies to total quotas, daily limits, and reconciled channel usage. The official column stays unchanged.
5. Select Test connection. The service checks only the URL you entered and follows no redirects. It detects the format, then sends two short requests per model to run a command, return its result, and get an answer. Tests count toward channel usage.

The detected format is Azure OpenAI, an Azure-compatible gateway, or an OpenAI-compatible gateway.

| Test result | Action |
| --- | --- |
| Answers and runs commands | Ready for tasks. |
| Cannot run commands | Use for tasks other than coding. |
| No streaming | The provider sends the entire answer at once. Check with the provider. |
| Missing usage | The channel estimates usage from request and response lengths. Hidden reasoning may make the estimate too low. |
| No web search | The server removes web search from tasks and marks the channel. |
| Different model returned | Usage follows the requested model. The channel turns red and alerts the admin once. It stays enabled. |
| Chat only | Ask the provider to enable `/v1/responses` for GPT tasks. |
| Missing deployment or model | Check the name. Wait a few minutes for a new Azure deployment before testing again. |
| Invalid key | Copy the key again and check that it belongs to this endpoint. |
| Insufficient balance | Add funds with the provider. |
| Insufficient permissions or restricted network | Check network settings and key permissions. |
| Insufficient tokens per minute (TPM) | Increase the deployment's TPM in Azure. |
| Content filter | The provider blocked the request. |

Models that fail the command test never appear as available.

The URL and key must pass before you can save. You can save failed models, but they appear in red and receive no tasks.

An invalid key, insufficient permissions, or a missing deployment disables the channel until it passes another test. Tasks move to another source. Insufficient balance, no available gateway route, and rate limits temporarily redirect tasks. Content filter errors pass through to the task. If the provider rejects an optional field that does not affect the result, the server drops it, retries once, and omits it in future requests. Except for web search, the server reports rejected fields that affect results and keeps them in the request.

See the Azure documentation for [Responses](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses), [Codex](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/codex), [v1 endpoints](https://learn.microsoft.com/en-us/azure/ai-foundry/openai/api-version-lifecycle), [web search](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/web-search), and [priority processing](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/priority-processing).

## Total quota

Edit any metered channel to set its total quota in USD, start date, and expiration date. Dates use UTC. Daily limits still apply.

- Usage reconciliation applies the channel multiplier to official rates, including long contexts and cache reads and writes. Web searches count separately using OpenAI's published estimate. Azure's rate is unverified.
- With a total quota, models without official rates cannot use the channel. The page identifies them. Image and video models require a previous USD usage report for that model on the same channel.
- Each request reserves estimated usage before it starts. Actual usage replaces the reservation at completion. Concurrent requests share the limit. The overrun cannot exceed one request. Missing usage is estimated from length. A disconnect consumes the reservation.
- When the remaining quota cannot start another task, dispatch stops assigning new tasks. Running tasks use the balance and then continue on another source.
- Site admins get one notification at each of 80%, 95%, and 100%.


