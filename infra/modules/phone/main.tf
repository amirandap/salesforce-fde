# What answers a call: the flow in Amazon Connect, the bot in Amazon Lex that turns speech into text
# and back, and the rule that tells when a call is over. The instance, its queue and its numbers
# already exist, and the conversation itself is in phone.py.

variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "permissions_boundary" { type = string }

variable "instance_id" {
  description = "Instance of Amazon Connect."
  type        = string
}

variable "queue_id" {
  description = "Queue of the people who take the calls that need one."
  type        = string
}

variable "voice" {
  description = "Voice that speaks, and its engine."
  type        = object({ name = string, engine = string })
}

variable "speech_model_arn" {
  description = "Speech to speech model of Bedrock, like Nova Sonic. Null uses the speech of Lex and Polly."
  type        = string
}

variable "function" {
  description = "Function that answers each turn."
  type        = object({ name = string, alias = string, arn = string })
}

locals {
  instance_arn = "arn:aws:connect:${var.region}:${var.account_id}:instance/${var.instance_id}"
  bots_arn     = "arn:aws:lex:${var.region}:${var.account_id}:bot-alias/*"
  locale       = "en_US"

  # Everything goes to the function, which knows what was said before. Lex needs one intent with
  # words of its own, and the other takes the rest.
  hook = {
    Enabled = true
    FulfillmentUpdatesSpecification = {
      Active           = true
      TimeoutInSeconds = 50
      StartResponse = {
        DelayInSeconds = 2
        AllowInterrupt = false
        MessageGroups  = [for text in ["One moment, please.", "Let me see."] : { Message = { PlainTextMessage = { Value = text } } }]
      }
      UpdateResponse = {
        FrequencyInSeconds = 8
        AllowInterrupt     = false
        MessageGroups      = [{ Message = { PlainTextMessage = { Value = "I am still on it, thank you for waiting." } } }]
      }
    }
    PostFulfillmentStatusSpecification = {
      for what in ["FailureResponse", "TimeoutResponse"] : what => {
        AllowInterrupt    = false
        MessageGroupsList = [{ Message = { PlainTextMessage = { Value = "Sorry, something went wrong." } } }]
      }
    }
  }

  bot = {
    Name                    = "${var.name}-phone"
    RoleArn                 = aws_iam_role.bot.arn
    DataPrivacy             = { ChildDirected = false }
    IdleSessionTTLInSeconds = 300
    AutoBuildBotLocales     = true
    BotLocales = [merge(
      {
        LocaleId               = local.locale
        NluConfidenceThreshold = 0.4
        VoiceSettings          = { VoiceId = var.voice.name, Engine = var.voice.engine }
        Intents = [
          {
            Name                = "Anything"
            SampleUtterances    = [for text in ["I need help", "I have a question"] : { Utterance = text }]
            FulfillmentCodeHook = local.hook
          },
          {
            Name                  = "FallbackIntent"
            ParentIntentSignature = "AMAZON.FallbackIntent"
            FulfillmentCodeHook   = local.hook
          },
        ]
      },
      var.speech_model_arn == null ? {} : {
        UnifiedSpeechSettings = { SpeechFoundationModel = { ModelArn = var.speech_model_arn } }
      },
    )]
  }

  # A version never changes, so a bot that did gets a new one with another name.
  version = "Version${substr(sha256(jsonencode({ for name, value in local.bot : name => value if name != "RoleArn" })), 0, 12)}"

  template = {
    AWSTemplateFormatVersion = "2010-09-09"
    Resources = {
      Bot = { Type = "AWS::Lex::Bot", Properties = local.bot }
      (local.version) = {
        Type                = "AWS::Lex::BotVersion"
        DeletionPolicy      = "Retain"
        UpdateReplacePolicy = "Retain"
        Properties = {
          BotId = { Ref = "Bot" }
          BotVersionLocaleSpecification = [{
            LocaleId                = local.locale
            BotVersionLocaleDetails = { SourceBotVersion = "DRAFT" }
          }]
        }
      }
      Live = {
        Type = "AWS::Lex::BotAlias"
        Properties = {
          BotId        = { Ref = "Bot" }
          BotAliasName = "live"
          BotVersion   = { "Fn::GetAtt" = [local.version, "BotVersion"] }
          BotAliasLocaleSettings = [{
            LocaleId = local.locale
            BotAliasLocaleSetting = {
              Enabled = true
              CodeHookSpecification = {
                LambdaCodeHook = { CodeHookInterfaceVersion = "1.0", LambdaArn = var.function.arn }
              }
            }
          }]
        }
      }
      Connect = {
        Type = "AWS::Connect::IntegrationAssociation"
        Properties = {
          InstanceId      = local.instance_arn
          IntegrationType = "LEX_BOT"
          IntegrationArn  = { "Fn::GetAtt" = ["Live", "Arn"] }
        }
      }
    }
    Outputs = { AliasArn = { Value = { "Fn::GetAtt" = ["Live", "Arn"] } } }
  }
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lexv2.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

data "aws_iam_policy_document" "bot" {
  #checkov:skip=CKV_AWS_356:Polly does not limit this action to a resource other than a lexicon

  statement {
    sid       = "Speak"
    actions   = ["polly:SynthesizeSpeech"]
    resources = ["*"]
  }

  dynamic "statement" {
    for_each = var.speech_model_arn == null ? [] : [1]
    content {
      sid       = "SpeakWithTheModel"
      actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithBidirectionalStream"]
      resources = [var.speech_model_arn]
    }
  }
}

resource "aws_iam_role" "bot" {
  name                 = "${var.name}-phone-bot"
  assume_role_policy   = data.aws_iam_policy_document.assume.json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy" "bot" {
  name   = "speak"
  role   = aws_iam_role.bot.id
  policy = data.aws_iam_policy_document.bot.json
}

# Terraform has no resource for the alias of a bot nor for its speech model. CloudFormation has both.
resource "aws_cloudformation_stack" "bot" {
  #checkov:skip=CKV_AWS_124:Terraform waits for the stack and shows its errors
  name          = "${var.name}-phone"
  template_body = jsonencode(local.template)

  depends_on = [aws_iam_role_policy.bot]
}

resource "aws_lambda_permission" "this" {
  for_each = {
    connect = { service = "connect.amazonaws.com", from = local.instance_arn }
    lex     = { service = "lexv2.amazonaws.com", from = local.bots_arn }
    events  = { service = "events.amazonaws.com", from = aws_cloudwatch_event_rule.ended.arn }
  }

  statement_id   = each.key
  action         = "lambda:InvokeFunction"
  function_name  = var.function.name
  qualifier      = var.function.alias
  principal      = each.value.service
  source_arn     = each.value.from
  source_account = var.account_id
}

resource "aws_connect_lambda_function_association" "this" {
  instance_id  = var.instance_id
  function_arn = var.function.arn
}

resource "aws_cloudwatch_event_rule" "ended" {
  name        = "${var.name}-phone-ended"
  description = "A call of the instance is over"
  event_pattern = jsonencode({
    source        = ["aws.connect"]
    "detail-type" = ["Amazon Connect Contact Event"]
    detail        = { eventType = ["DISCONNECTED"], channel = ["VOICE"], instanceArn = [local.instance_arn] }
  })
}

resource "aws_cloudwatch_event_target" "ended" {
  rule = aws_cloudwatch_event_rule.ended.name
  arn  = var.function.arn
}

# The flow. Whatever fails on the way ends with a person.
locals {
  steps = {
    voice = {
      type   = "UpdateContactTextToSpeechVoice"
      with   = { TextToSpeechVoice = var.voice.name, TextToSpeechEngine = title(var.voice.engine), TextToSpeechStyle = "None" }
      next   = "start"
      errors = { NoMatchingError = "start" }
    }
    start = {
      type = "InvokeLambdaFunction"
      with = {
        LambdaFunctionARN          = var.function.arn
        InvocationTimeLimitSeconds = "8"
        InvocationType             = "SYNCHRONOUS"
        ResponseValidation         = { ResponseType = "STRING_MAP" }
      }
      next   = "answer"
      errors = { NoMatchingError = "queue" }
    }
    answer = {
      type   = "Compare"
      with   = { ComparisonValue = "$.External.answer" }
      when   = { yes = "say" }
      errors = { NoMatchingCondition = "queue" }
    }
    # The notice comes before anything is recorded.
    say = {
      type   = "MessageParticipant"
      with   = { Text = "$.External.say" }
      next   = "record"
      errors = { NoMatchingError = "queue" }
    }
    record = {
      type   = "Compare"
      with   = { ComparisonValue = "$.External.record" }
      when   = { yes = "recording" }
      errors = { NoMatchingCondition = "talk" }
    }
    recording = {
      type = "UpdateContactRecordingAndAnalyticsBehavior"
      with = {
        VoiceBehavior = {
          VoiceRecordingBehavior = { RecordedParticipants = ["Agent", "Customer"], IVRRecordingBehavior = "Enabled" }
        }
      }
      next   = "talk"
      errors = { NoMatchingError = "talk" }
    }
    talk = {
      type = "ConnectParticipantWithLexBot"
      with = {
        Text                 = "$.External.ask"
        LexV2Bot             = { AliasArn = aws_cloudformation_stack.bot.outputs["AliasArn"] }
        LexSessionAttributes = { contact_id = "$.ContactId" }
      }
      next   = "after"
      errors = { InputTimeLimitExceeded = "after", NoMatchingCondition = "after", NoMatchingError = "sorry" }
    }
    after = {
      type   = "Compare"
      with   = { ComparisonValue = "$.Lex.SessionAttributes.next" }
      when   = { goodbye = "hang_up", message = "hang_up", person = "summary" }
      errors = { NoMatchingCondition = "sorry" }
    }
    # What the person sees when the call arrives, so nobody has to tell it twice.
    summary = {
      type   = "UpdateContactAttributes"
      with   = { Attributes = { summary = "$.Lex.SessionAttributes.summary" }, TargetContact = "Current" }
      next   = "queue"
      errors = { NoMatchingError = "queue" }
    }
    sorry = {
      type   = "MessageParticipant"
      with   = { Text = "Sorry, I will put you through to a person." }
      next   = "queue"
      errors = { NoMatchingError = "queue" }
    }
    queue = {
      type   = "UpdateContactTargetQueue"
      with   = { QueueId = "${local.instance_arn}/queue/${var.queue_id}" }
      next   = "transfer"
      errors = { NoMatchingError = "nobody" }
    }
    transfer = {
      type   = "TransferContactToQueue"
      with   = {}
      next   = "hang_up"
      errors = { QueueAtCapacity = "nobody", NoMatchingError = "nobody" }
    }
    nobody = {
      type   = "MessageParticipant"
      with   = { Text = "Nobody can take your call right now. Please call again later. Goodbye." }
      next   = "hang_up"
      errors = { NoMatchingError = "hang_up" }
    }
    hang_up = { type = "DisconnectParticipant", with = {} }
  }
}

resource "aws_connect_contact_flow" "this" {
  instance_id = var.instance_id
  name        = "${var.name}-phone"
  description = "Answers with the assistant, and with a person when it has to"
  type        = "CONTACT_FLOW"

  content = jsonencode({
    Version     = "2019-10-30"
    StartAction = "voice"
    Actions = [for name, step in local.steps : {
      Identifier = name
      Type       = step.type
      Parameters = step.with
      Transitions = merge(
        try({ NextAction = step.next }, {}),
        {
          Errors     = [for error, next in try(step.errors, {}) : { ErrorType = error, NextAction = next }]
          Conditions = [for value, next in try(step.when, {}) : { NextAction = next, Condition = { Operator = "Equals", Operands = [value] } }]
        },
      )
    }]
  })

  depends_on = [aws_connect_lambda_function_association.this, aws_lambda_permission.this]
}

output "flow_id" {
  description = "Flow to choose for the phone number."
  value       = aws_connect_contact_flow.this.contact_flow_id
}

output "template" {
  value = aws_cloudformation_stack.bot.template_body
}

output "steps" {
  description = "For the tests: where each step of the flow can go."
  value = {
    for name, step in local.steps : name => concat(
      compact([try(step.next, "")]), values(try(step.errors, {})), values(try(step.when, {})),
    )
  }
}
