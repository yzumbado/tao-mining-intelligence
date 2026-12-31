"""CDK Stack for TAO Mining Intelligence Pipeline.

All resources designed for AWS free tier:
- Lambda: Container Image, ARM64, per-function timeouts and daily invocation budgets
- DynamoDB: On-demand, single table (25GB free storage)
- S3: Two buckets with finite retention (raw 90d, derived metrics 180d)
- SQS: Standard queues (1M free requests/month)
- SNS: Standard topic (1M free publishes/month)
- EventBridge: Scheduler with explicit retry caps (14M free invocations/month)
- CloudFront: Distribution (1TB free transfer/month)
- CloudWatch: 10 alarms, 10 custom metrics, 5GB log ingestion free
"""

from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    Tags,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cloudwatch_actions,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_dynamodb as dynamodb,
    aws_ecr_assets as ecr_assets,
    aws_events as events,
    aws_events_targets as targets,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_lambda_event_sources as lambda_events,
    aws_logs as logs,
    aws_s3 as s3,
    aws_sns as sns,
    aws_sns_subscriptions as subs,
    aws_sqs as sqs,
    aws_ssm as ssm,
)
from constructs import Construct


class TaoPipelineStack(Stack):
    """Complete infrastructure for the TAO Mining Intelligence Pipeline."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Cost allocation tag (activate in Billing > Cost allocation tags).
        Tags.of(self).add("Project", "TaoMiningIntelligence")

        # =====================================================================
        # Storage: DynamoDB
        # =====================================================================
        table = dynamodb.Table(
            self, "PipelineTable",
            table_name="tao-pipeline",
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            time_to_live_attribute="ttl",
            removal_policy=RemovalPolicy.RETAIN,
        )

        # =====================================================================
        # Storage: S3 Buckets
        # =====================================================================
        data_bucket = s3.Bucket(
            self, "DataBucket",
            bucket_name=f"tao-intelligence-{self.account}",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="compress-old-raw",
                    prefix="raw/",
                    transitions=[
                        s3.Transition(
                            storage_class=s3.StorageClass.INFREQUENT_ACCESS,
                            transition_after=Duration.days(30),
                        )
                    ],
                    expiration=Duration.days(90),
                ),
                s3.LifecycleRule(
                    id="expire-derived-metrics",
                    prefix="derived/metrics/",
                    expiration=Duration.days(180),
                ),
                s3.LifecycleRule(
                    id="expire-snapshot-raw",
                    prefix="snapshot-raw/",
                    expiration=Duration.days(90),
                ),
                s3.LifecycleRule(
                    id="expire-snapshots",
                    prefix="snapshots/",
                    expiration=Duration.days(180),
                ),
            ],
        )

        site_bucket = s3.Bucket(
            self, "SiteBucket",
            bucket_name=f"tao-intelligence-site-{self.account}",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # =====================================================================
        # Messaging: SQS + SNS
        # =====================================================================
        collection_dlq = sqs.Queue(
            self, "CollectionDLQ",
            queue_name="tao-collection-dlq",
            retention_period=Duration.days(14),
        )

        collection_queue = sqs.Queue(
            self, "CollectionQueue",
            queue_name="tao-collection",
            visibility_timeout=Duration.seconds(120),
            dead_letter_queue=sqs.DeadLetterQueue(
                max_receive_count=3,
                queue=collection_dlq,
            ),
        )

        process_dlq = sqs.Queue(
            self, "ProcessSubnetDLQ",
            queue_name="tao-process-subnet-dlq",
            retention_period=Duration.days(14),
        )

        process_queue = sqs.Queue(
            self, "ProcessSubnetQueue",
            queue_name="tao-process-subnet",
            visibility_timeout=Duration.minutes(15),
            dead_letter_queue=sqs.DeadLetterQueue(
                max_receive_count=3,
                queue=process_dlq,
            ),
        )

        # =====================================================================
        # Secrets: Parameter Store
        # =====================================================================
        ssm.StringParameter(
            self, "PriceApiKey",
            parameter_name="/tao-pipeline/coingecko-api-key",
            string_value="placeholder",
            description="CoinGecko API key (set actual value via console)",
        )

        # =====================================================================
        # Compute: Lambda Functions (Container Image)
        # =====================================================================
        import os
        lambda_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "lambda")

        # Orchestrator REMOVED — replaced by Discovery Lambda (AD18)

        subnet_collector_fn = _lambda.DockerImageFunction(
            self, "SubnetCollectorLambda",
            function_name="tao-subnet-collector",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.subnet_collector.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=1024,
            timeout=Duration.seconds(30),
            retry_attempts=0,
            reserved_concurrent_executions=10,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
                "BUCKET_NAME": data_bucket.bucket_name,
                "PROCESS_QUEUE_URL": process_queue.queue_url,
                "PROCESS_DLQ_URL": process_dlq.queue_url,
                "COLLECTION_QUEUE_URL": collection_queue.queue_url,
                "COLLECTION_DLQ_URL": collection_dlq.queue_url,
                "TAO_COLLECTION_QUEUE_URL": collection_queue.queue_url,
                "TAO_COLLECTION_DLQ_URL": collection_dlq.queue_url,
                "SNAPSHOT_SPINE_CONFIG_REQUIRED": "true",
            },
            log_group=logs.LogGroup(self, "SubnetCollectorLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )

        processor_fn = _lambda.DockerImageFunction(
            self, "ProcessorLambda",
            function_name="tao-processor",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.processor.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=512,
            timeout=Duration.seconds(15),
            retry_attempts=0,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
                "BUCKET_NAME": data_bucket.bucket_name,
                "PROCESS_QUEUE_URL": process_queue.queue_url,
                "PROCESS_DLQ_URL": process_dlq.queue_url,
                "SNAPSHOT_SPINE_CONFIG_REQUIRED": "true",
            },
            log_group=logs.LogGroup(self, "ProcessorLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )

        finalizer_fn = _lambda.DockerImageFunction(
            self, "FinalizerLambda",
            function_name="tao-finalizer",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.finalizer.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=512,
            timeout=Duration.seconds(120),
            retry_attempts=0,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
                "BUCKET_NAME": data_bucket.bucket_name,
                "SITE_BUCKET_NAME": site_bucket.bucket_name,
                "SNAPSHOT_SPINE_CONFIG_REQUIRED": "true",
            },
            log_group=logs.LogGroup(self, "FinalizerLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )

        # =====================================================================
        # Event Sources: SQS → Lambda
        # =====================================================================
        # SubnetCollector: invoked directly by EventBridge Scheduler (AD18)
        # Collection queue event source REMOVED — no longer needed

        processor_fn.add_event_source(
            lambda_events.SqsEventSource(process_queue, batch_size=1)
        )

        # Finalizer/Aggregator: invoked directly by Processor (AD18)
        # Completion queue event source REMOVED — no longer needed

        # Snapshot controller: hourly tick and snapshot sweep
        snapshot_controller_fn = _lambda.DockerImageFunction(
            self, "SnapshotControllerLambda",
            function_name="tao-snapshot-controller",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.snapshot_controller.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=256,
            timeout=Duration.seconds(60),
            retry_attempts=0,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
                "BUCKET_NAME": data_bucket.bucket_name,
                "SITE_BUCKET_NAME": site_bucket.bucket_name,
                "COLLECTION_QUEUE_URL": collection_queue.queue_url,
                "COLLECTION_DLQ_URL": collection_dlq.queue_url,
                "TAO_COLLECTION_QUEUE_URL": collection_queue.queue_url,
                "TAO_COLLECTION_DLQ_URL": collection_dlq.queue_url,
                "PROCESS_QUEUE_URL": process_queue.queue_url,
                "PROCESS_DLQ_URL": process_dlq.queue_url,
                "SNAPSHOT_SPINE_CONFIG_REQUIRED": "true",
            },
            log_group=logs.LogGroup(self, "SnapshotControllerLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )

        # tao-collection becomes the snapshot work queue for the slim worker.
        subnet_collector_fn.add_event_source(
            lambda_events.SqsEventSource(collection_queue, batch_size=1)
        )

        # Hourly snapshot controller rule; target retry policy is explicitly 0.
        events.Rule(
            self, "HourlySnapshotController",
            rule_name="tao-hourly-snapshot-controller",
            schedule=events.Schedule.cron(minute="5"),
            targets=[targets.LambdaFunction(
                snapshot_controller_fn, retry_attempts=0)],
        )

        # =====================================================================
        # Scheduling: EventBridge
        # =====================================================================
        # Scheduling: EventBridge + Scheduler Role
        # =====================================================================
        # EventBridge Scheduler: role for invoking SubnetCollector
        scheduler_role = iam.Role(
            self, "SchedulerExecutionRole",
            role_name="tao-scheduler-execution",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
            inline_policies={
                "InvokeCollector": iam.PolicyDocument(statements=[
                    iam.PolicyStatement(
                        actions=["lambda:InvokeFunction"],
                        resources=[subnet_collector_fn.function_arn],
                    )
                ])
            },
        )

        # DailyTrigger REMOVED — replaced by hourly Discovery Lambda (AD18)

        # Discovery Lambda: hourly safety net for independent refresh (AD18)
        discovery_fn = _lambda.DockerImageFunction(
            self, "DiscoveryLambda",
            function_name="tao-discovery",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.discovery.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=256,
            timeout=Duration.seconds(60),
            retry_attempts=0,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
                "SUBNET_COLLECTOR_ARN": subnet_collector_fn.function_arn,
                "SCHEDULER_ROLE_ARN": scheduler_role.role_arn,
                "SITE_BUCKET_NAME": site_bucket.bucket_name,
                "SNAPSHOT_SPINE_CONFIG_REQUIRED": "true",
            },
            log_group=logs.LogGroup(self, "DiscoveryLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )
        table.grant_read_write_data(discovery_fn)
        discovery_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["scheduler:CreateSchedule", "scheduler:GetSchedule"],
            resources=[f"arn:aws:scheduler:{self.region}:{self.account}:schedule/default/tao-subnet-*",
                       f"arn:aws:scheduler:{self.region}:{self.account}:schedule/default/tao-research-*"],
        ))
        discovery_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["iam:PassRole"],
            resources=[scheduler_role.role_arn],
        ))

        # EventBridge rules for autonomous pipeline operation
        events.Rule(
            self, "HourlyDiscovery",
            rule_name="tao-hourly-discovery",
            schedule=events.Schedule.rate(Duration.hours(1)),
            targets=[targets.LambdaFunction(discovery_fn)],
        )

        # Finalizer: daily schedule at 06:00 UTC (cost optimization — was per-subnet)
        events.Rule(
            self, "DailyFinalizer",
            rule_name="tao-daily-finalizer",
            schedule=events.Schedule.cron(hour="6", minute="0"),
            targets=[targets.LambdaFunction(finalizer_fn)],
        )

        # Finalizer: second run at 18:00 UTC to catch subnets that collected after 06:00
        events.Rule(
            self, "DailyFinalizerEvening",
            rule_name="tao-daily-finalizer-evening",
            schedule=events.Schedule.cron(hour="18", minute="0"),
            targets=[targets.LambdaFunction(finalizer_fn)],
        )

        # =====================================================================
        # Researcher Lambda (Stage 2 — subnet repo analysis)
        # =====================================================================
        researcher_fn = _lambda.DockerImageFunction(
            self, "ResearcherLambda",
            function_name="tao-researcher",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.researcher.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=256,
            timeout=Duration.seconds(30),
            retry_attempts=0,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
                "BUCKET_NAME": data_bucket.bucket_name,
            },
            log_group=logs.LogGroup(self, "ResearcherLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )
        table.grant_read_write_data(researcher_fn)
        data_bucket.grant_read_write(researcher_fn)
        researcher_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter/tao-pipeline/github-token"],
        ))

        # Discovery needs to schedule researcher invocations
        discovery_fn.add_environment("RESEARCHER_ARN", researcher_fn.function_arn)

        # Scheduler role needs to invoke researcher
        scheduler_role.add_to_policy(iam.PolicyStatement(
            actions=["lambda:InvokeFunction"],
            resources=[researcher_fn.function_arn],
        ))

        # =====================================================================
        # Market Observer Lambda (10-min cache + history writer)
        # =====================================================================
        market_observer_fn = _lambda.DockerImageFunction(
            self, "MarketObserverLambda",
            function_name="tao-market-observer",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.market_observer.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=256,
            timeout=Duration.seconds(120),
            retry_attempts=0,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
            },
            log_group=logs.LogGroup(self, "MarketObserverLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )
        table.grant_read_write_data(market_observer_fn)
        market_observer_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
        ))

        # Market Observer: hourly price + pool_tao snapshots
        events.Rule(
            self, "MarketObserverSchedule",
            rule_name="tao-market-observer-hourly",
            schedule=events.Schedule.rate(Duration.minutes(60)),
            targets=[targets.LambdaFunction(market_observer_fn)],
        )

        # Market Observer alarm is defined in the monitoring section below,
        # where the SNS topic is available.

        # =====================================================================
        # Strategizer Lambda (Stage 3 — personalized allocation recommendations)
        # =====================================================================
        strategizer_fn = _lambda.DockerImageFunction(
            self, "StrategizerLambda",
            function_name="tao-strategizer",
            code=_lambda.DockerImageCode.from_image_asset(
                directory=lambda_dir,
                cmd=["src.strategizer.handler.handle"],
                platform=ecr_assets.Platform.LINUX_ARM64,
            ),
            architecture=_lambda.Architecture.ARM_64,
            memory_size=256,
            timeout=Duration.seconds(60),
            retry_attempts=0,
            environment={
                "PIPELINE_ENV": "aws",
                "HOME": "/tmp",
                "TABLE_NAME": table.table_name,
                "BUCKET_NAME": data_bucket.bucket_name,
                "SITE_BUCKET_NAME": site_bucket.bucket_name,
            },
            log_group=logs.LogGroup(self, "StrategizerLogs",
                                    retention=logs.RetentionDays.ONE_MONTH),
        )
        finalizer_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "TaoPipeline"}},
        ))
        table.grant_read_write_data(strategizer_fn)
        data_bucket.grant_read_write(strategizer_fn)
        site_bucket.grant_read(strategizer_fn)

        # Finalizer can invoke Strategizer (async, controlled by threshold)
        finalizer_fn.add_environment("STRATEGIZER_ARN", strategizer_fn.function_arn)
        strategizer_fn.grant_invoke(finalizer_fn)

        # =====================================================================
        # IAM: Least Privilege
        # =====================================================================
        table.grant_read_write_data(subnet_collector_fn)
        table.grant_read_write_data(processor_fn)
        table.grant_read_write_data(finalizer_fn)
        table.grant_read_write_data(snapshot_controller_fn)

        data_bucket.grant_read_write(subnet_collector_fn)
        data_bucket.grant_read_write(processor_fn)
        data_bucket.grant_read(finalizer_fn)
        data_bucket.grant_put(finalizer_fn)
        data_bucket.grant_read_write(snapshot_controller_fn)

        site_bucket.grant_put(finalizer_fn)

        process_queue.grant_send_messages(subnet_collector_fn)
        collection_queue.grant_send_messages(subnet_collector_fn)
        collection_dlq.grant_send_messages(subnet_collector_fn)
        process_queue.grant_send_messages(processor_fn)
        process_dlq.grant_send_messages(processor_fn)
        collection_queue.grant_send_messages(snapshot_controller_fn)
        process_queue.grant_send_messages(snapshot_controller_fn)

        # Controller can list the schedule group and delete legacy subnet schedules.
        snapshot_controller_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["scheduler:ListSchedules"],
            resources=[f"arn:aws:scheduler:{self.region}:{self.account}:schedule-group/default"],
        ))
        snapshot_controller_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["scheduler:DeleteSchedule"],
            resources=[f"arn:aws:scheduler:{self.region}:{self.account}:schedule/default/tao-subnet-*"],
        ))
        snapshot_controller_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject", "s3:PutObject"],
            resources=[
                data_bucket.arn_for_objects("*"),
                site_bucket.arn_for_objects("data/snapshot_status.json"),
            ],
        ))
        snapshot_controller_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "TaoPipeline"}},
        ))

        # Processor needs to create/delete schedules
        processor_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["scheduler:CreateSchedule", "scheduler:DeleteSchedule",
                     "scheduler:GetSchedule"],
            resources=[f"arn:aws:scheduler:{self.region}:{self.account}:schedule/default/tao-subnet-*"],
        ))
        processor_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["iam:PassRole"],
            resources=[scheduler_role.role_arn],
        ))

        # Add env vars for self-scheduling
        processor_fn.add_environment("SUBNET_COLLECTOR_ARN", subnet_collector_fn.function_arn)
        processor_fn.add_environment("SCHEDULER_ROLE_ARN", scheduler_role.role_arn)

        # =====================================================================
        # Monitoring: DLQ Alarms + Staleness
        # =====================================================================
        alert_topic = sns.Topic(self, "AlertTopic", topic_name="tao-pipeline-alerts")
        alert_action = cloudwatch_actions.SnsAction(alert_topic)

        # One aggregated DLQ alarm (2026-12-31 coverage adjustment): the two
        # per-queue alarms are combined so the snapshot-controller error alarm
        # can be added without exceeding the 10-alarm free-tier limit. FILL
        # treats an empty metric as zero and MAX alerts if either DLQ is
        # non-empty. CloudWatch requires the array form MAX([...]); the
        # positional form was rejected at deploy.
        dlq_alarm = cloudwatch.Alarm(
            self, "DlqNotEmptyAlarm",
            alarm_name="tao-dlq-not-empty",
            metric=cloudwatch.MathExpression(
                expression="MAX([FILL(m_collection, 0), FILL(m_process, 0)])",
                using_metrics={
                    "m_collection": cloudwatch.Metric(
                        namespace="AWS/SQS",
                        metric_name="ApproximateNumberOfMessagesVisible",
                        dimensions_map={"QueueName": "tao-collection-dlq"},
                        statistic="Maximum",
                        period=Duration.minutes(5),
                    ),
                    "m_process": cloudwatch.Metric(
                        namespace="AWS/SQS",
                        metric_name="ApproximateNumberOfMessagesVisible",
                        dimensions_map={"QueueName": "tao-process-subnet-dlq"},
                        statistic="Maximum",
                        period=Duration.minutes(5),
                    ),
                },
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        dlq_alarm.add_alarm_action(alert_action)

        # Staleness alarm: fires if Discovery Lambda reports stale subnets
        alert_topic.add_subscription(
            subs.EmailSubscription("yzumbado@gmail.com")
        )

        # Conformance alarm: the Finalizer's post-condition checks publish the
        # number of findings. This replaces a duration alarm that was redundant
        # (a Finalizer that hits its timeout already raises an error) and keeps
        # the account at 10 alarms, the free tier limit. A previous all-zero APY
        # run produced only log lines and went unnoticed for months.
        conformance_alarm = cloudwatch.Alarm(
            self, "ConformanceFindingsAlarm",
            alarm_name="tao-conformance-findings",
            metric=cloudwatch.Metric(
                namespace="TaoPipeline",
                metric_name="ConformanceFindings",
                statistic="Maximum",
                period=Duration.hours(1),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        conformance_alarm.add_alarm_action(alert_action)

        # Market observer data-health alarm. The old Lambda Errors alarm was
        # blind to successful-but-empty runs and flapped on missing 5-minute
        # data because the function runs hourly.
        market_observer_alarm = cloudwatch.Alarm(
            self, "MarketObserverFailingAlarm",
            alarm_name="tao-market-observer-failing",
            metric=cloudwatch.Metric(
                namespace="TaoPipeline",
                metric_name="MarketObserverSubnetsObserved",
                statistic="Minimum",
                period=Duration.hours(1),
            ),
            threshold=1,
            evaluation_periods=2,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        market_observer_alarm.add_alarm_action(alert_action)

        staleness_alarm = cloudwatch.Alarm(
            self, "StalenessAlarm",
            alarm_name="tao-subnets-stale",
            metric=cloudwatch.Metric(
                namespace="TaoPipeline",
                metric_name="StaleSubnets",
                statistic="Maximum",
                period=Duration.hours(1),
            ),
            threshold=10,
            evaluation_periods=2,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        staleness_alarm.add_alarm_action(alert_action)

        # Discovery Lambda needs cloudwatch:PutMetricData + scheduler:ListSchedules
        discovery_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "TaoPipeline"}},
        ))
        discovery_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["scheduler:ListSchedules"],
            resources=["*"],
        ))
        discovery_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["scheduler:DeleteSchedule"],
            resources=[f"arn:aws:scheduler:{self.region}:{self.account}:schedule/default/tao-subnet-*"],
        ))
        discovery_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject", "s3:PutObject"],
            resources=[
                site_bucket.arn_for_objects("data/snapshot_status.json"),
            ],
        ))

        # Lambda error alarms. The threshold must be reachable at the function's
        # real volume: the Finalizer runs twice a day and Discovery once an hour,
        # so a "5 errors in 15 minutes" threshold could never fire for them.
        for fn, name, errors_to_alarm in [
            (subnet_collector_fn, "Collector", 5),
            (processor_fn, "Processor", 5),
            (finalizer_fn, "Finalizer", 1),
            (discovery_fn, "Discovery", 1),
        ]:
            error_alarm = cloudwatch.Alarm(
                self, f"{name}ErrorAlarm",
                alarm_name=f"tao-{name.lower()}-errors",
                metric=fn.metric_errors(period=Duration.minutes(15)),
                threshold=errors_to_alarm,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            error_alarm.add_alarm_action(alert_action)

        snapshot_controller_error_alarm = cloudwatch.Alarm(
            self, "SnapshotControllerErrorAlarm",
            alarm_name="tao-snapshot-controller-errors",
            metric=cloudwatch.Metric(
                namespace="AWS/Lambda",
                metric_name="Errors",
                dimensions_map={"FunctionName": "tao-snapshot-controller"},
                statistic="Sum",
                period=Duration.minutes(15),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        snapshot_controller_error_alarm.add_alarm_action(alert_action)

        # Pipeline liveness alarm, published by Discovery in all modes.
        liveness_alarm = cloudwatch.Alarm(
            self, "PipelineLivenessAlarm",
            alarm_name="tao-pipeline-liveness",
            metric=cloudwatch.Metric(
                namespace="TaoPipeline",
                metric_name="PipelineLivenessFindings",
                statistic="Maximum",
                period=Duration.hours(1),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        liveness_alarm.add_alarm_action(alert_action)

        # =====================================================================
        # Budget: Hard cost limit ($1/month)
        # =====================================================================
        from aws_cdk import aws_budgets as budgets

        budgets.CfnBudget(
            self, "CostBudget",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(
                    amount=1.0,
                    unit="USD",
                ),
                budget_name="tao-pipeline-monthly-limit-v2",
            ),
            notifications_with_subscribers=[
                budgets.CfnBudget.NotificationWithSubscribersProperty(
                    notification=budgets.CfnBudget.NotificationProperty(
                        notification_type="ACTUAL",
                        comparison_operator="GREATER_THAN",
                        threshold=50,
                        threshold_type="PERCENTAGE",
                    ),
                    subscribers=[
                        budgets.CfnBudget.SubscriberProperty(
                            subscription_type="EMAIL",
                            address="yzumbado@gmail.com",
                        )
                    ],
                ),
                budgets.CfnBudget.NotificationWithSubscribersProperty(
                    notification=budgets.CfnBudget.NotificationProperty(
                        notification_type="FORECASTED",
                        comparison_operator="GREATER_THAN",
                        threshold=100,
                        threshold_type="PERCENTAGE",
                    ),
                    subscribers=[
                        budgets.CfnBudget.SubscriberProperty(
                            subscription_type="EMAIL",
                            address="yzumbado@gmail.com",
                        )
                    ],
                ),
            ],
        )

        # Cost anomaly detection is intentionally NOT managed here. The account
        # already has the single dimensional monitor AWS allows
        # (Default-Services-Monitor), so creating another fails with
        # "Limit exceeded". Its subscription threshold ($100 and 40%) is
        # lowered with scripts/tighten_anomaly_alerts.sh instead.

        # =====================================================================
        # CDN: CloudFront
        # =====================================================================
        distribution = cloudfront.Distribution(
            self, "SiteDistribution",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            ),
            default_root_object="index.html",
        )

        # Pass distribution ID to Finalizer for cache invalidation
        finalizer_fn.add_environment(
            "CLOUDFRONT_DISTRIBUTION_ID", distribution.distribution_id)

        # Grant Finalizer permission to create invalidations
        distribution.grant_create_invalidation(finalizer_fn)
